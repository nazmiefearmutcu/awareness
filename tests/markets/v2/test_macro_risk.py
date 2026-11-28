"""Macro risk collector (FRED keyless CSV + US Treasury yield curve). No network: real fixtures and a fake fetcher."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import FetchError, FetchResult
from awareness.markets.sentiment.macro_risk import (
    FRED_SERIES,
    MacroRiskCollector,
    parse_fred_csv,
    parse_treasury_xml,
    points_from_curve,
    points_from_fred,
)
from awareness.markets.store import MarketsStore

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "v2" / "macro"


def _fred_text(series: str) -> str:
    return (FIXTURES / f"fred_{series}.csv").read_text(encoding="utf-8")


EMPTY_TREASURY_FEED = (
    b'<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom" '
    b'xmlns:d="http://schemas.microsoft.com/ado/2007/08/dataservices" '
    b'xmlns:m="http://schemas.microsoft.com/ado/2007/08/dataservices/metadata"></feed>'
)


def _treasury_bytes(yyyymm: str) -> bytes:
    path = FIXTURES / f"treasury_{yyyymm}.xml"
    return path.read_bytes() if path.exists() else EMPTY_TREASURY_FEED  # served month without rows


class FakeFetcher:
    """Serves fixtures by FRED series id and Treasury month; anything else is refused like a 404."""

    def __init__(
        self,
        *,
        fail_series: set[str] | None = None,
        fail_all: bool = False,
        served_months: frozenset[str] = frozenset({"202610", "202611"}),
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.fail_series = fail_series or set()
        self.fail_all = fail_all
        self.served_months = served_months

    async def get(
        self, url: str, *, profile: str = "bot", params: dict[str, Any] | None = None, **_: Any
    ) -> FetchResult:
        self.calls.append((url, params))
        if self.fail_all:
            raise FetchError(url, 503, "service unavailable")
        if "fredgraph" in url:
            series = params["id"]
            if series in self.fail_series:
                raise FetchError(url, 404, "not served")
            content = _fred_text(series).encode("utf-8")
        else:
            yyyymm = url.split("field_tdr_date_value_month=")[1]
            if yyyymm not in self.served_months:
                raise FetchError(url, 404, "not served")
            content = _treasury_bytes(yyyymm)
        return FetchResult(url=url, status=200, content=content, headers={}, fetched_at=NOW)

    def fred_cosd_calls(self) -> list[str]:
        return [params["cosd"] for url, params in self.calls if params and "fredgraph" in url]

    def treasury_months(self) -> list[str]:
        return [
            url.split("field_tdr_date_value_month=")[1] for url, _ in self.calls if "home.treasury" in url
        ]


def _ctx(tmp_path: Path, http: FakeFetcher, store: MarketsStore | None = None) -> CollectorContext:
    settings = MarketsSettings(data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon")
    return CollectorContext(
        settings=settings,
        store=store or MarketsStore(tmp_path / "m.sqlite"),
        http=http,  # type: ignore[arg-type]
        registry=None,  # type: ignore[arg-type]
        now=lambda: NOW,
    )


# ── FRED CSV ─────────────────────────────────────────────────────────────


def test_parse_fred_csv_real_fixture_maps_dates_and_values() -> None:
    rows = parse_fred_csv(_fred_text("DGS10"), "DGS10")
    assert rows[0] == (date(2024, 11, 1), 4.37)
    assert rows[1] == (date(2024, 11, 4), 4.31)
    assert rows[-1] == (date(2026, 11, 25), 4.85)
    assert [d for d, _ in rows] == sorted(d for d, _ in rows)
    # FRED leaves holidays blank (no value); those rows are skipped, the rest are kept.
    data_lines = [line for line in _fred_text("DGS10").splitlines()[1:] if line.split(",")[1].strip()]
    assert len(rows) == len(data_lines)


def test_parse_fred_csv_skips_missing_dot_blank_and_malformed_rows() -> None:
    text = (
        _fred_text("DGS10")
        .replace("2024-11-04,4.31", "2024-11-04,.")
        .replace("2024-11-05,4.26", "2024-11-05,")
    )
    text += "not-a-date,1.0\n2026-12-01,abc\n"
    rows = parse_fred_csv(text, "DGS10")
    dates = {d for d, _ in rows}
    assert date(2024, 11, 4) not in dates
    assert date(2024, 11, 5) not in dates
    assert date(2024, 11, 1) in dates
    assert date(2026, 12, 1) not in dates


def test_parse_fred_csv_rejects_unexpected_header() -> None:
    with pytest.raises(ValueError):
        parse_fred_csv(_fred_text("DGS10"), "DGS2")


def test_weekly_series_frequency_and_points_from_fred() -> None:
    rows = parse_fred_csv(_fred_text("NFCI"), "NFCI")
    points = points_from_fred("NFCI", rows, fetched_at=NOW, url="https://fred.example/x")
    assert FRED_SERIES["NFCI"] == "weekly"
    first = points[0]
    assert first.indicator == "fred.NFCI"
    assert first.ts == datetime(2024, 11, 1, 0, 0, tzinfo=UTC)
    assert first.value == -0.447
    assert first.meta == {"frequency": "weekly"}
    assert first.source.provider == "fred"
    assert first.source.url == "https://fred.example/x"
    assert first.source.fetched_at == NOW


# ── Treasury XML ─────────────────────────────────────────────────────────


def test_parse_treasury_xml_real_fixture() -> None:
    rows = parse_treasury_xml(_treasury_bytes("202611"))
    assert len(rows) == 18
    assert rows[0]["date"] == date(2026, 11, 2)
    assert rows[0]["yields"] == {
        "1M": 4.05,
        "3M": 4.21,
        "6M": 4.25,
        "1Y": 4.38,
        "2Y": 4.59,
        "5Y": 4.70,
        "10Y": 4.91,
        "30Y": 5.28,
    }
    assert rows[-1]["date"] == date(2026, 11, 27)
    assert rows[-1]["yields"]["10Y"] == 4.94


def test_parse_treasury_xml_missing_tenor_is_absent_not_zero() -> None:
    xml = _treasury_bytes("202611").replace(
        b'<d:BC_10YEAR m:type="Edm.Double">4.91</d:BC_10YEAR>',
        b'<d:BC_10YEAR m:type="Edm.Double" m:null="true"></d:BC_10YEAR>',
        1,
    )
    first = parse_treasury_xml(xml)[0]
    assert "10Y" not in first["yields"]
    assert first["yields"]["2Y"] == 4.59


def test_parse_treasury_xml_empty_feed_and_malformed() -> None:
    empty = (
        b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom" '
        b'xmlns:d="http://schemas.microsoft.com/ado/2007/08/dataservices" '
        b'xmlns:m="http://schemas.microsoft.com/ado/2007/08/dataservices/metadata"></feed>'
    )
    assert parse_treasury_xml(empty) == []
    with pytest.raises(ValueError):
        parse_treasury_xml(b"<feed><entry>")


def test_points_from_curve_tenors_and_slopes() -> None:
    rows = parse_treasury_xml(_treasury_bytes("202611"))
    points = points_from_curve(rows, fetched_at=NOW, url="https://treasury.example/x")
    by_key = {(p.indicator, p.ts): p for p in points}
    first_ts = datetime(2026, 11, 2, 21, 0, tzinfo=UTC)
    assert by_key[("ust.yield:10Y", first_ts)].value == 4.91
    assert by_key[("ust.yield:10Y", first_ts)].source.provider == "treasury"
    assert by_key[("ust.slope:2s10s", first_ts)].value == 0.32  # 4.91 - 4.59
    assert by_key[("ust.slope:3m10y", first_ts)].value == 0.70  # 4.91 - 4.21
    assert by_key[("ust.slope:2s10s", first_ts)].source.basis == "derived"
    last_ts = datetime(2026, 11, 27, 21, 0, tzinfo=UTC)
    assert by_key[("ust.slope:2s10s", last_ts)].value == 0.25  # 4.94 - 4.69
    assert by_key[("ust.slope:3m10y", last_ts)].value == 0.59  # 4.94 - 4.35


def test_slope_absent_when_a_leg_is_missing() -> None:
    xml = _treasury_bytes("202611").replace(
        b'<d:BC_2YEAR m:type="Edm.Double">4.59</d:BC_2YEAR>',
        b'<d:BC_2YEAR m:type="Edm.Double" m:null="true"></d:BC_2YEAR>',
        1,
    )
    points = points_from_curve(parse_treasury_xml(xml), fetched_at=NOW, url="u")
    first_ts = datetime(2026, 11, 2, 21, 0, tzinfo=UTC)
    slopes = {(p.indicator, p.ts) for p in points if p.indicator.startswith("ust.slope")}
    assert ("ust.slope:2s10s", first_ts) not in slopes
    assert ("ust.slope:3m10y", first_ts) in slopes


# ── collector ────────────────────────────────────────────────────────────


async def test_collector_run_stores_fred_and_treasury(tmp_path: Path) -> None:
    http = FakeFetcher()
    ctx = _ctx(tmp_path, http)
    result = await MacroRiskCollector().run(ctx)
    assert result.items > 0
    assert result.notes  # the unserved Treasury months are reported, not hidden
    latest_10y = ctx.store.latest_indicator("ust.yield:10Y")
    assert latest_10y is not None
    assert latest_10y.ts == datetime(2026, 11, 27, 21, 0, tzinfo=UTC)
    assert latest_10y.value == 4.94
    assert ctx.store.latest_indicator("fred.DGS10").value == 4.85
    assert ctx.store.latest_indicator("fred.DGS10").ts == datetime(2026, 11, 25, tzinfo=UTC)


async def test_first_run_requests_five_years_then_incremental(tmp_path: Path) -> None:
    store = MarketsStore(tmp_path / "m.sqlite")
    first = FakeFetcher()
    await MacroRiskCollector().run(_ctx(tmp_path, first, store))
    assert set(first.fred_cosd_calls()) == {"2021-11-29"}
    assert len(first.fred_cosd_calls()) == len(FRED_SERIES)

    second = FakeFetcher()
    await MacroRiskCollector().run(_ctx(tmp_path, second, store))
    # DGS10 last stored observation 2026-11-25 -> cosd = 2026-11-15 (10 days of overlap)
    cosd_by_series = {
        params["id"]: params["cosd"] for url, params in second.calls if params and "fredgraph" in url
    }
    assert cosd_by_series["DGS10"] == "2026-11-15"
    assert cosd_by_series["NFCI"] == "2026-11-10"  # last NFCI observation 2026-11-20 - 10 days


async def test_treasury_backfill_is_incremental(tmp_path: Path) -> None:
    store = MarketsStore(tmp_path / "m.sqlite")
    served = frozenset({"202509", "202610", "202611"})
    first = FakeFetcher(served_months=served)
    await MacroRiskCollector().run(_ctx(tmp_path, first, store))
    months = first.treasury_months()
    assert len(months) == 24  # backfill window on first run
    assert months[-1] == "202611" and months[-2] == "202610"

    second = FakeFetcher(served_months=served)
    await MacroRiskCollector().run(_ctx(tmp_path, second, store))
    fetched = second.treasury_months()
    # current and previous month always re-fetched; months already fetched successfully are not repeated
    assert "202611" in fetched and "202610" in fetched
    assert "202509" not in fetched  # fetched successfully on the first run, so not repeated
    assert len(set(fetched)) == len(fetched)


async def test_one_failing_series_is_a_note_not_a_failure(tmp_path: Path) -> None:
    http = FakeFetcher(fail_series={"NFCI"})
    ctx = _ctx(tmp_path, http)
    result = await MacroRiskCollector().run(ctx)
    assert any(note.startswith("fred.NFCI") for note in result.notes)
    assert ctx.store.latest_indicator("fred.STLFSI4") is not None
    assert ctx.store.latest_indicator("fred.NFCI") is None  # never invented


async def test_all_sources_failing_raises_fetch_error(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, FakeFetcher(fail_all=True))
    with pytest.raises(FetchError):
        await MacroRiskCollector().run(ctx)


def test_collector_metadata() -> None:
    collector = MacroRiskCollector()
    assert collector.name == "sent.macro_risk"
    assert collector.interval_s == 21600
    assert collector.lock_group is None
