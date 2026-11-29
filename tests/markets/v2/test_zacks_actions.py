"""Zacks dividend and split calendars: verified columns on real payloads, ids that merge with Nasdaq, collector."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from awareness.markets.calendar.corporate import corp_event_id
from awareness.markets.calendar.zacks_actions import (
    ZacksCorporateActionsCollector,
    actions_url,
    parse_zacks_dividends,
    parse_zacks_splits,
)
from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import FetchError, FetchResult
from awareness.markets.models import CorpEvent, ProviderRef
from awareness.markets.store import MarketsStore

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "v2" / "zacks"
DAY = date(2026, 12, 1)
NOW = datetime(2026, 11, 29, 2, tzinfo=UTC)


def _load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_url_is_noon_utc_and_carries_the_type() -> None:
    url = actions_url(DAY, 5)
    ts = int(re.search(r"date=(\d+)", url).group(1))
    assert datetime.fromtimestamp(ts, UTC) == datetime(2026, 12, 1, 12, tzinfo=UTC)
    assert "type=5" in url and url.endswith(f"&_={ts}")


def test_dividends_map_verified_columns() -> None:
    events = parse_zacks_dividends(_load("zacks_dividends_2026-12-01.js"), day=DAY, fetched_at=NOW, url="u")
    assert len(events) == 107
    ko = next(e for e in events if e.symbol == "KO")
    assert ko.type == "dividend" and ko.company == "Coca-Cola" and ko.date == DAY and ko.status == "confirmed"
    assert ko.fields["amount"] == 0.53 and ko.fields["yield_pct"] == 2.17
    assert ko.fields["pay_date"] == "2026-12-15" and ko.fields["price"] == 97.40
    assert ko.id == corp_event_id("dividend", "KO", DAY, repr(0.53))  # same id as the Nasdaq parser's
    assert all(e.sources[0].provider == "zacks" for e in events)


def test_dividend_rows_for_another_ex_date_are_skipped() -> None:
    events = parse_zacks_dividends(_load("zacks_dividends_2026-12-01.js"), day=date(2026, 12, 2), fetched_at=NOW, url="u")
    assert events == []


def test_splits_keep_the_factor_and_direction() -> None:
    events = {e.symbol: e for e in parse_zacks_splits(_load("zacks_splits_2026-12-01.js"), day=DAY, fetched_at=NOW, url="u")}
    assert set(events) == {"CBSH", "HXHX"}
    assert events["CBSH"].fields["ratio"] == "1.05:1" and events["CBSH"].fields["kind"] == "forward"
    reverse = events["HXHX"].fields
    assert reverse["ratio_first"] < reverse["ratio_second"] and reverse["kind"] == "reverse"
    assert events["CBSH"].status == "scheduled"


class FakeHttp:
    def __init__(self, by_type: dict[int, str]) -> None:
        self.by_type = by_type
        self.calls: list[str] = []

    async def get(self, url: str, **_: Any) -> FetchResult:
        self.calls.append(url)
        kind = int(re.search(r"type=(\d+)", url).group(1))
        day = datetime.fromtimestamp(int(re.search(r"date=(\d+)", url).group(1)), UTC).date()
        if kind == 99:
            raise FetchError(url, 503, "down")
        body = self.by_type.get(kind) if day == DAY else 'window.app_data = { "data" : [ ] };'
        return FetchResult(url=url, status=200, content=(body or "").encode("utf-8"), headers={}, fetched_at=NOW)


async def _no_sleep(_: float) -> None:
    return None


def _ctx(tmp_path: Path, http: FakeHttp) -> CollectorContext:
    return CollectorContext(settings=MarketsSettings(data_dir=tmp_path / "m"), store=MarketsStore(tmp_path / "s.sqlite"),
                            http=http, registry=None, now=lambda: NOW)  # type: ignore[arg-type]


def test_collector_stores_and_merges_with_frozen_nasdaq_rows(tmp_path: Path) -> None:
    http = FakeHttp({5: _load("zacks_dividends_2026-12-01.js"), 4: _load("zacks_splits_2026-12-01.js")})
    ctx = _ctx(tmp_path, http)
    nasdaq = CorpEvent(id=corp_event_id("dividend", "KO", DAY, repr(0.53)), type="dividend", symbol="KO",
                       company="Coca-Cola Company (The)", date=DAY, status="confirmed",
                       fields={"amount": 0.53, "record_date": "2026-12-01"},
                       sources=[ProviderRef(provider="nasdaq", fetched_at=datetime(2026, 11, 9, tzinfo=UTC))])
    ctx.store.upsert_corp_events([nasdaq])
    result = asyncio.run(ZacksCorporateActionsCollector(sleep=_no_sleep).run(ctx))
    assert result.notes[0] == "dividends=107 splits=2"
    merged = ctx.store.get_corp(nasdaq.id)
    assert merged is not None and {s.provider for s in merged.sources} == {"nasdaq", "zacks"}
    assert merged.fields["record_date"] == "2026-12-01" and merged.fields["pay_date"] == "2026-12-15"
    assert len(http.calls) % 2 == 0  # both calendars for every business day in the window
