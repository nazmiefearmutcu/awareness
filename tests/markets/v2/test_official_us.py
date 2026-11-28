"""Official US data (T06): Census schedule parsing, BLS/FRED parsing, compute_actual rules and collectors.

Network is never touched: a fake fetcher serves the real fixtures under tests/markets/fixtures/v2/official_us/.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from awareness.markets.calendar import official_us as us
from awareness.markets.calendar.econ_common import event_id
from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import FetchError, FetchResult
from awareness.markets.models import EconEvent, ProviderRef
from awareness.markets.store import MarketsStore

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "v2" / "official_us"
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


def _text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def rules() -> dict[str, us.SeriesRule]:
    return {rule.name: rule for rule in us.load_series_rules()}


@pytest.fixture(scope="module")
def bls_obs() -> dict[str, list[tuple[date, float]]]:
    parsed = us.parse_bls_response(json.loads(_text("bls_timeseries.json")))
    return {sid: [(date(y, m, 1), v) for y, m, v in rows] for sid, rows in parsed.items()}


# ── rules file ────────────────────────────────────────────────────────────


def test_rules_file_covers_the_required_series(rules: dict[str, us.SeriesRule]) -> None:
    required = {
        "cpi_mm",
        "core_cpi_mm",
        "cpi_yy",
        "core_cpi_yy",
        "nonfarm_payrolls",
        "unemployment_rate",
        "average_hourly_earnings_mm",
        "ppi_mm",
        "initial_jobless_claims",
        "retail_sales_mm",
        "core_pce_mm",
        "pce_yy",
        "gdp_qq_annualised",
        "industrial_production_mm",
        "housing_starts",
        "jolts_job_openings",
    }
    assert required <= set(rules)
    assert rules["cpi_mm"].series == "CUSR0000SA0" and rules["cpi_mm"].transform == "pct_change"
    assert (
        rules["initial_jobless_claims"].frequency == "weekly"
        and rules["initial_jobless_claims"].suffix == "K"
    )


def test_match_rule_is_anchored_and_respects_order(rules: dict[str, us.SeriesRule]) -> None:
    all_rules = list(rules.values())
    assert us.match_rule("CPI (m/m)", all_rules).name == "cpi_mm"  # type: ignore[union-attr]
    assert us.match_rule("Core CPI (m/m)", all_rules).name == "core_cpi_mm"  # type: ignore[union-attr]
    assert us.match_rule("Non-Farm Employment Change", all_rules).name == "nonfarm_payrolls"  # type: ignore[union-attr]
    assert us.match_rule("ADP Non-Farm Employment Change", all_rules) is None
    assert us.match_rule("Average Hourly Earnings (YoY)", all_rules) is None
    assert us.match_rule("Continuing Jobless Claims", all_rules) is None


def test_load_series_rules_rejects_malformed_entry(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text(
        "series:\n  - name: x\n    pattern: '^X$'\n    source: bls\n    series: S\n    transform: bogus\n"
        "    scale: 1\n    decimals: 1\n    suffix: '%'\n    frequency: monthly\n    lag_periods: 1\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="invalid"):
        us.load_series_rules(bad)


# ── parsers ───────────────────────────────────────────────────────────────


def test_parse_bls_fixture_maps_monthly_periods_only() -> None:
    parsed = us.parse_bls_response(json.loads(_text("bls_timeseries.json")))
    assert len(parsed) == 8
    assert (2026, 10, 337.476) in parsed["CUSR0000SA0"]
    assert all(1 <= month <= 12 for rows in parsed.values() for _, month, _ in rows)
    # the Oct 2025 CPI value is absent from the BLS response (not published, 2025 funding lapse)
    assert (2025, 10) not in {(y, m) for y, m, _ in parsed["CUUR0000SA0"]}


def test_parse_bls_refused_request_raises() -> None:
    payload = {"status": "REQUEST_NOT_PROCESSED", "message": ["daily threshold reached"], "Results": {}}
    with pytest.raises(ValueError, match="BLS refused"):
        us.parse_bls_response(payload)


def test_parse_bls_drops_blank_and_annual_values() -> None:
    payload = {
        "status": "REQUEST_SUCCEEDED",
        "Results": {
            "series": [
                {
                    "seriesID": "S",
                    "data": [
                        {"year": "2026", "period": "M10", "value": "-"},
                        {"year": "2026", "period": "M13", "value": "5.0"},
                        {"year": "2026", "period": "M09", "value": "4.0"},
                    ],
                }
            ]
        },
    }
    assert us.parse_bls_response(payload) == {"S": [(2026, 9, 4.0)]}


def test_parse_fred_csv_fixture_and_missing_marker() -> None:
    icsa = us.parse_fred_csv(_text("fred_ICSA.csv"))
    assert icsa[-1] == (date(2026, 11, 21), 189000.0)
    assert len(icsa) > 100
    assert us.parse_fred_csv("observation_date,X\n2026-01-01,.\n2026-02-01,5\n") == [(date(2026, 2, 1), 5.0)]


def test_parse_fred_csv_rejects_non_csv_page() -> None:
    with pytest.raises(ValueError, match="header"):
        us.parse_fred_csv("<html><body>blocked</body></html>")


def test_parse_census_calendar_maps_fields_on_real_fixture() -> None:
    events = us.parse_census_calendar(
        _text("census_calendar.html"),
        fetched_at=NOW,
        url=us.CENSUS_CALENDAR_URL,
        start=date(2026, 11, 21),
        end=date(2027, 1, 27),
    )
    by_title = {event.title: event for event in events}
    construction = by_title["Construction Spending (Construction Put in Place)"]
    assert construction.country == "US" and construction.currency == "USD"
    # 10:00 AM New York on 4 January 2027 (EST, UTC-5) is 15:00 UTC
    assert construction.scheduled_at == datetime(2027, 1, 4, 15, 0, tzinfo=UTC)
    assert construction.all_day is False
    assert construction.description == "Period covered: November 2026"
    assert construction.sources[0].provider == "census"
    assert construction.sources[0].url == us.CENSUS_CALENDAR_URL
    assert len(events) == 12


def test_parse_census_calendar_blank_time_is_all_day_and_bad_rows_skipped() -> None:
    html = """<table id="calendar"><tr><th>Indicator</th><th>Release Date</th><th>Time</th><th>Period</th></tr>
    <tr><td><a href="/x">Advance Monthly Sales</a></td><td>March 3, 2027</td><td></td><td>February 2027</td></tr>
    <tr><td>Broken Date Indicator</td><td>soon</td><td>8:30 AM</td><td>x</td></tr>
    <tr><td class="hiden">only hidden</td></tr></table>"""
    events = us.parse_census_calendar(
        html, fetched_at=NOW, url=us.CENSUS_CALENDAR_URL, start=date(2027, 1, 1), end=date(2027, 12, 31)
    )
    assert [e.title for e in events] == ["Advance Monthly Sales"]
    assert events[0].all_day is True
    assert events[0].scheduled_at == datetime(2027, 3, 3, 0, 0, tzinfo=UTC)


def test_parse_census_rss_fixture() -> None:
    items = us.parse_census_rss(_text("census_indicator.xml").encode("utf-8"))
    assert len(items) == 18
    assert items[0][0] == "Advance Retail Inventories"
    assert items[0][1] == datetime(2026, 11, 27, 13, 30, tzinfo=UTC)


# ── compute_actual ────────────────────────────────────────────────────────


def test_cpi_mm_from_real_bls_fixture(rules: dict[str, us.SeriesRule], bls_obs: dict) -> None:
    # Oct 2026 (337.476) over Sep 2026 (336.298) is +0.35%, shown with one decimal
    assert us.compute_actual(rules["cpi_mm"], bls_obs["CUSR0000SA0"], date(2026, 11, 10)) == (
        "0.4%",
        0.4,
        "%",
    )


def test_nfp_diff_matches_the_published_value(rules: dict[str, us.SeriesRule], bls_obs: dict) -> None:
    # 159,293 (Oct 2026) minus the Sep 2026 level; the stored Nasdaq actual for this release is 165K
    assert us.compute_actual(rules["nonfarm_payrolls"], bls_obs["CES0000000001"], date(2026, 11, 6)) == (
        "165K",
        165.0,
        "K",
    )


def test_unemployment_level_and_average_hourly_earnings(
    rules: dict[str, us.SeriesRule], bls_obs: dict
) -> None:
    assert us.compute_actual(rules["unemployment_rate"], bls_obs["LNS14000000"], date(2026, 11, 6)) == (
        "4.1%",
        4.1,
        "%",
    )
    assert us.compute_actual(
        rules["average_hourly_earnings_mm"], bls_obs["CES0500000003"], date(2026, 11, 6)
    )[0] == ("0.4%")


def test_yoy_refused_when_year_ago_period_is_missing(rules: dict[str, us.SeriesRule], bls_obs: dict) -> None:
    assert us.compute_actual(rules["cpi_yy"], bls_obs["CUUR0000SA0"], date(2026, 11, 10)) is None


def test_claims_weekly_uses_the_week_ending_before_release(rules: dict[str, us.SeriesRule]) -> None:
    icsa = us.parse_fred_csv(_text("fred_ICSA.csv"))
    assert us.compute_actual(rules["initial_jobless_claims"], icsa, date(2026, 11, 26)) == (
        "189K",
        189.0,
        "K",
    )


def test_claims_stale_observation_is_refused(rules: dict[str, us.SeriesRule]) -> None:
    icsa = us.parse_fred_csv(_text("fred_ICSA.csv"))
    # week ending 21 Nov is 12 days before a 3 Dec release: no observation in the 9-day window
    assert us.compute_actual(rules["initial_jobless_claims"], icsa, date(2026, 12, 3)) is None


def test_monthly_unpublished_reference_period_is_refused(
    rules: dict[str, us.SeriesRule], bls_obs: dict
) -> None:
    truncated = [row for row in bls_obs["CUSR0000SA0"] if row[0] < date(2026, 10, 1)]
    assert us.compute_actual(rules["cpi_mm"], truncated, date(2026, 11, 10)) is None


def test_pct_change_negative_and_level_scaled_million(rules: dict[str, us.SeriesRule]) -> None:
    pct = us.SeriesRule(
        name="t",
        pattern=re.compile("t"),
        source="fred",
        series="T",
        transform="pct_change",
        scale=1,
        decimals=1,
        suffix="%",
        frequency="monthly",
        lag_periods=1,
    )
    assert us.compute_actual(
        pct, [(date(2026, 9, 1), 100.0), (date(2026, 10, 1), 99.7)], date(2026, 11, 10)
    ) == (
        "-0.3%",
        -0.3,
        "%",
    )
    assert us.compute_actual(rules["housing_starts"], [(date(2026, 10, 1), 1309.0)], date(2026, 11, 18)) == (
        "1.309M",
        1.309,
        "M",
    )


def test_quarterly_gdp_reference_is_previous_quarter(rules: dict[str, us.SeriesRule]) -> None:
    gdp = [(date(2026, 4, 1), 2.2), (date(2026, 7, 1), 4.3)]
    assert us.compute_actual(rules["gdp_qq_annualised"], gdp, date(2026, 11, 25)) == ("4.3%", 4.3, "%")


# ── collectors ────────────────────────────────────────────────────────────


class FakeFetcher:
    """Serves fixtures by URL prefix; records every request."""

    def __init__(self, routes: dict[str, bytes | Exception]) -> None:
        self.routes = routes
        self.gets = []
        self.posts = []
        self.post_kwargs: list[dict] = []

    def _answer(self, url: str) -> FetchResult:
        for prefix, body in self.routes.items():
            if url.startswith(prefix):
                if isinstance(body, Exception):
                    raise body
                return FetchResult(url=url, status=200, content=body, headers={}, fetched_at=NOW)
        raise FetchError(url, 404, "no fixture for this URL")

    async def get(self, url: str, **_kw: object) -> FetchResult:
        self.gets.append(url)
        return self._answer(url)

    async def post_json(self, url: str, *, json_body: dict, **kw: object) -> FetchResult:
        self.posts.append((url, json_body))
        self.post_kwargs.append(dict(kw))
        return self._answer(url)


def _context(tmp_path: Path, http: FakeFetcher, now: datetime, **settings: object) -> CollectorContext:
    tmp_path.mkdir(parents=True, exist_ok=True)
    store = MarketsStore(tmp_path / "m.sqlite")
    config = MarketsSettings(
        data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon", **settings
    )
    return CollectorContext(settings=config, store=store, http=http, registry=None, now=lambda: now)  # type: ignore[arg-type]


def _us_event(title: str, released: datetime, *, actual: str | None = None) -> EconEvent:
    return EconEvent(
        id=event_id("US", title, released),
        country="US",
        currency="USD",
        title=title,
        category="inflation" if "CPI" in title else None,
        scheduled_at=released,
        importance=3,
        actual=actual,
        sources=[ProviderRef(provider="nasdaq", url="https://api.nasdaq.com/test", fetched_at=released)],
    )


def _fixture_routes() -> dict[str, bytes | Exception]:
    return {
        "https://api.bls.gov/publicAPI/v1/timeseries/data/": _text("bls_timeseries.json").encode("utf-8"),
        "https://fred.stlouisfed.org/graph/fredgraph.csv?id=ICSA&": _text("fred_ICSA.csv").encode("utf-8"),
        "https://fred.stlouisfed.org/graph/fredgraph.csv?id=RSAFS&": _text("fred_RSAFS.csv").encode("utf-8"),
        "https://fred.stlouisfed.org/graph/fredgraph.csv?id=PCEPILFE&": _text("fred_PCEPILFE.csv").encode(
            "utf-8"
        ),
    }


def _stored(ctx: CollectorContext, title: str) -> EconEvent:
    rows = [
        e
        for e in ctx.store.query_econ(NOW - timedelta(days=30), NOW + timedelta(days=30))
        if e.title == title
    ]
    assert len(rows) == 1
    return rows[0]


def test_collector_fills_released_events_and_leaves_stored_actuals_alone(tmp_path: Path) -> None:
    http = FakeFetcher(_fixture_routes())
    ctx = _context(tmp_path, http, datetime(2026, 11, 27, 12, 0, tzinfo=UTC))
    claims_at = datetime(2026, 11, 26, 13, 30, tzinfo=UTC)
    retail_at = datetime(2026, 11, 25, 13, 30, tzinfo=UTC)
    pce_at = datetime(2026, 11, 25, 13, 30, tzinfo=UTC)
    ctx.store.upsert_econ_events(
        [
            _us_event("Initial Jobless Claims", claims_at),
            _us_event("Retail Sales (m/m)", retail_at),
            _us_event("Core PCE Price Index (m/m)", pce_at),
            _us_event("Unemployment Rate", datetime(2026, 11, 6, 13, 30, tzinfo=UTC), actual="4.2%"),
        ]
    )

    result = asyncio.run(us.UsActualsCollector().run(ctx))
    assert result.items == 3
    claims = _stored(ctx, "Initial Jobless Claims")
    assert (claims.actual, claims.actual_value, claims.unit) == ("189K", 189.0, "K")
    assert claims.status == "released"
    assert {s.provider for s in claims.sources} >= {"nasdaq", "fred"}
    assert _stored(ctx, "Retail Sales (m/m)").actual == "0.2%"
    assert _stored(ctx, "Core PCE Price Index (m/m)").actual == "0.3%"
    # an event that already has an actual is not a candidate and keeps its value
    assert _stored(ctx, "Unemployment Rate").actual == "4.2%"
    assert all("bls" not in url for url in http.gets)  # no BLS-mapped event in the window
    assert http.posts == []


def test_collector_leaves_not_yet_updated_events_alone(tmp_path: Path) -> None:
    http = FakeFetcher(_fixture_routes())
    ctx = _context(tmp_path, http, datetime(2026, 12, 5, 12, 0, tzinfo=UTC))
    ctx.store.upsert_econ_events(
        [
            _us_event(
                "Nonfarm Payrolls", datetime(2026, 12, 4, 13, 30, tzinfo=UTC)
            ),  # Nov 2026 not published
            _us_event(
                "Initial Jobless Claims", datetime(2026, 12, 3, 13, 30, tzinfo=UTC)
            ),  # newest week is 12 days old
        ]
    )

    result = asyncio.run(us.UsActualsCollector().run(ctx))
    assert result.items == 0
    assert any("await the official release" in note for note in result.notes)
    assert _stored(ctx, "Nonfarm Payrolls").actual is None
    assert _stored(ctx, "Initial Jobless Claims").actual is None


def test_bls_daily_budget_is_respected(tmp_path: Path) -> None:

    released = datetime(2026, 11, 26, 13, 30, tzinfo=UTC)
    # budget already spent for today: no BLS request, the BLS-mapped event stays empty
    exhausted = FakeFetcher(_fixture_routes())
    ctx = _context(tmp_path / "spent", exhausted, datetime(2026, 11, 27, 12, 0, tzinfo=UTC))
    ctx.store.upsert_econ_events([_us_event("CPI (m/m)", released)])
    ctx.store.kv_set("bls.requests:2026-11-27", 20)
    result = asyncio.run(us.UsActualsCollector().run(ctx))
    assert exhausted.posts == []
    assert any("budget" in note for note in result.notes)
    assert _stored(ctx, "CPI (m/m)").actual is None

    # a fresh day: exactly one POST for all BLS series, counted in kv
    fresh = FakeFetcher(_fixture_routes())
    ctx2 = _context(tmp_path / "fresh", fresh, datetime(2026, 11, 27, 12, 0, tzinfo=UTC))
    ctx2.store.upsert_econ_events([_us_event("CPI (m/m)", released)])
    asyncio.run(us.UsActualsCollector().run(ctx2))
    assert len(fresh.posts) == 1
    url, body = fresh.posts[0]
    assert url == us.BLS_V1_URL
    assert "registrationkey" not in body
    assert body["startyear"] == "2025" and body["endyear"] == "2026"
    assert ctx2.store.kv_get("bls.requests:2026-11-27") == 1
    assert _stored(ctx2, "CPI (m/m)").actual == "0.4%"


def test_bls_post_sends_no_retries_and_the_keyed_path_uses_v2(tmp_path: Path) -> None:
    released = datetime(2026, 11, 26, 13, 30, tzinfo=UTC)
    keyless = FakeFetcher(_fixture_routes())
    ctx = _context(tmp_path / "keyless", keyless, datetime(2026, 11, 27, 12, 0, tzinfo=UTC))
    ctx.store.upsert_econ_events([_us_event("CPI (m/m)", released)])
    asyncio.run(us.UsActualsCollector().run(ctx))
    assert keyless.post_kwargs and keyless.post_kwargs[0].get("max_retries") == 0  # one POST = one budget unit

    routes = _fixture_routes()
    v1_body = next(body for prefix, body in routes.items() if prefix.startswith(us.BLS_V1_URL))
    routes[us.BLS_V2_URL] = v1_body
    keyed = FakeFetcher(routes)
    ctx2 = _context(tmp_path / "keyed", keyed, datetime(2026, 11, 27, 12, 0, tzinfo=UTC), bls_api_key="test-key")
    ctx2.store.upsert_econ_events([_us_event("CPI (m/m)", released)])
    asyncio.run(us.UsActualsCollector().run(ctx2))
    url, body = keyed.posts[0]
    assert url == us.BLS_V2_URL and body["registrationkey"] == "test-key"


def test_collector_raises_when_every_official_source_fails(tmp_path: Path) -> None:

    http = FakeFetcher({"https://fred.stlouisfed.org/": FetchError("u", 503, "down")})
    ctx = _context(tmp_path, http, datetime(2026, 11, 27, 12, 0, tzinfo=UTC))
    ctx.store.upsert_econ_events(
        [_us_event("Initial Jobless Claims", datetime(2026, 11, 26, 13, 30, tzinfo=UTC))]
    )
    with pytest.raises(FetchError):
        asyncio.run(us.UsActualsCollector().run(ctx))


def test_census_collector_stores_schedule_and_notes_rss(tmp_path: Path) -> None:

    http = FakeFetcher(
        {
            us.CENSUS_CALENDAR_URL: _text("census_calendar.html").encode("utf-8"),
            us.CENSUS_RSS_URL: _text("census_indicator.xml").encode("utf-8"),
        }
    )
    ctx = _context(tmp_path, http, datetime(2026, 11, 28, 12, 0, tzinfo=UTC))
    result = asyncio.run(us.CensusIndicatorsCollector().run(ctx))
    assert result.items > 0
    assert any("census RSS: 18 item(s)" in note for note in result.notes)
    stored = ctx.store.query_econ(datetime(2026, 11, 21, tzinfo=UTC), datetime(2027, 1, 27, tzinfo=UTC))
    titles = {e.title for e in stored}
    assert "Construction Spending (Construction Put in Place)" in titles


def test_census_collector_rss_failure_is_a_note_not_a_failure(tmp_path: Path) -> None:

    http = FakeFetcher(
        {
            us.CENSUS_CALENDAR_URL: _text("census_calendar.html").encode("utf-8"),
            us.CENSUS_RSS_URL: FetchError("rss", 503, "down"),
        }
    )
    ctx = _context(tmp_path, http, datetime(2026, 11, 28, 12, 0, tzinfo=UTC))
    result = asyncio.run(us.CensusIndicatorsCollector().run(ctx))
    assert result.items > 0
    assert any("RSS unavailable" in note for note in result.notes)


def test_collector_names_and_intervals() -> None:
    assert (us.CensusIndicatorsCollector.name, us.CensusIndicatorsCollector.interval_s) == (
        "econ.census",
        21600,
    )
    assert (us.UsActualsCollector.name, us.UsActualsCollector.interval_s) == ("econ.us_actuals", 1800)
    assert us.CensusIndicatorsCollector.lock_group == us.UsActualsCollector.lock_group == "econ"


def _stored_in(ctx: CollectorContext, title: str, start: datetime, end: datetime) -> EconEvent:
    rows = [e for e in ctx.store.query_econ(start, end) if e.title == title]
    assert len(rows) == 1
    return rows[0]


def _bls_payload(series: dict[str, list[tuple[int, int, str]]]) -> bytes:
    body = {
        "status": "REQUEST_SUCCEEDED",
        "message": [],
        "Results": {
            "series": [
                {
                    "seriesID": sid,
                    "data": [{"year": str(y), "period": f"M{m:02d}", "value": v} for y, m, v in rows],
                }
                for sid, rows in series.items()
            ]
        },
    }
    return json.dumps(body).encode("utf-8")


def test_census_non_xml_rss_keeps_the_schedule(tmp_path: Path) -> None:
    http = FakeFetcher(
        {
            us.CENSUS_CALENDAR_URL: _text("census_calendar.html").encode("utf-8"),
            us.CENSUS_RSS_URL: b"<html><body>Access denied</body>",
        }
    )
    ctx = _context(tmp_path, http, datetime(2026, 11, 28, 12, 0, tzinfo=UTC))
    result = asyncio.run(us.CensusIndicatorsCollector().run(ctx))
    assert result.items > 0
    assert any("census RSS unavailable" in note for note in result.notes)
    stored = ctx.store.query_econ(datetime(2026, 11, 21, tzinfo=UTC), datetime(2027, 1, 27, tzinfo=UTC))
    assert "Construction Spending (Construction Put in Place)" in {e.title for e in stored}


def test_january_yoy_cpi_fills_from_december_two_years_back(tmp_path: Path) -> None:
    payload = _bls_payload({"CUUR0000SA0": [(2024, 12, "320.0"), (2025, 12, "326.4")]})
    http = FakeFetcher({us.BLS_V1_URL: payload})
    ctx = _context(tmp_path, http, datetime(2026, 1, 14, 12, 0, tzinfo=UTC))
    ctx.store.upsert_econ_events([_us_event("CPI (y/y)", datetime(2026, 1, 13, 13, 30, tzinfo=UTC))])
    asyncio.run(us.UsActualsCollector().run(ctx))
    assert len(http.posts) == 1
    assert http.posts[0][1]["startyear"] == "2024"
    stored = _stored_in(ctx, "CPI (y/y)", datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))
    assert (stored.actual, stored.actual_value, stored.unit) == ("2.0%", 2.0, "%")


def test_permanently_refused_bls_event_does_not_starve_a_later_release(tmp_path: Path) -> None:
    # CPI (y/y) for Nov 2026 is refused by design (Oct 2025 base missing), so it stays pending for 3 days.
    http = FakeFetcher(_fixture_routes())
    start = datetime(2026, 11, 10, 14, 0, tzinfo=UTC)
    ctx = _context(tmp_path, http, start)
    clock = {"now": start}
    ctx.now = lambda: clock["now"]  # type: ignore[method-assign]
    ctx.store.upsert_econ_events([_us_event("CPI (y/y)", datetime(2026, 11, 10, 13, 30, tzinfo=UTC))])
    collector = us.UsActualsCollector()
    for step in range(20):  # ten hours of 30-minute runs
        clock["now"] = start + timedelta(minutes=30 * step)
        if step == 12:
            # a publishable release arrives mid-day; its value is in the fixture (Oct 2026)
            ctx.store.upsert_econ_events([_us_event("CPI (m/m)", clock["now"] - timedelta(minutes=20))])
        asyncio.run(collector.run(ctx))
    assert len(http.posts) <= 8
    assert ctx.store.kv_get("bls.requests:2026-11-10") <= 8
    assert _stored(ctx, "CPI (m/m)").actual == "0.4%"
    assert _stored(ctx, "CPI (y/y)").actual is None


def test_all_day_release_resolves_the_release_month_not_the_previous_one(tmp_path: Path) -> None:
    # An all-day row dated 2026-12-01 is stored at 00:00 UTC. Its release day is December 1, so CPI (m/m)
    # must read the November reference period (lag 1). October alone must never be written as the actual.
    december = _us_event("CPI (m/m)", datetime(2026, 12, 1, 0, 0, tzinfo=UTC)).model_copy(
        update={"all_day": True}
    )
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    october_only = _bls_payload({"CUSR0000SA0": [(2026, 9, "325.0"), (2026, 10, "326.3")]})
    ctx = _context(tmp_path / "october", FakeFetcher({us.BLS_V1_URL: october_only}), now)
    ctx.store.upsert_econ_events([december])
    asyncio.run(us.UsActualsCollector().run(ctx))
    assert (
        _stored_in(
            ctx, "CPI (m/m)", datetime(2026, 11, 25, tzinfo=UTC), datetime(2026, 12, 5, tzinfo=UTC)
        ).actual
        is None
    )

    with_november = _bls_payload(
        {"CUSR0000SA0": [(2026, 9, "325.0"), (2026, 10, "326.3"), (2026, 11, "327.0")]}
    )
    http = FakeFetcher({us.BLS_V1_URL: with_november})
    ctx = _context(tmp_path / "november", http, now)
    ctx.store.upsert_econ_events([december])
    asyncio.run(us.UsActualsCollector().run(ctx))
    stored = _stored_in(
        ctx, "CPI (m/m)", datetime(2026, 11, 25, tzinfo=UTC), datetime(2026, 12, 5, tzinfo=UTC)
    )
    # November over October: 327.0 / 326.3 - 1 = 0.21% -> "0.2%" (October over September would give 0.4%)
    assert (stored.actual, stored.actual_value, stored.unit) == ("0.2%", 0.2, "%")


def test_cooling_bls_event_marker_is_unchanged_by_another_events_post(tmp_path: Path) -> None:
    now = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)
    http = FakeFetcher(
        {us.BLS_V1_URL: _bls_payload({"CUSR0000SA0": [(2026, 8, "325.0"), (2026, 9, "325.5")]})}
    )
    ctx = _context(tmp_path, http, now)
    yoy = _us_event("CPI (y/y)", datetime(2026, 11, 10, 13, 30, tzinfo=UTC))
    mm = _us_event("CPI (m/m)", datetime(2026, 11, 11, 8, 0, tzinfo=UTC))
    ctx.store.upsert_econ_events([yoy, mm])
    cooling = {"misses": 2, "last": (now - timedelta(minutes=10)).isoformat()}  # 60 min back-off, not yet due
    ctx.store.kv_set(us.BLS_MISS_KEY.format(event=yoy.id), cooling)

    asyncio.run(us.UsActualsCollector().run(ctx))

    assert len(http.posts) == 1  # the due CPI (m/m) event triggered the only POST
    assert (
        ctx.store.kv_get(us.BLS_MISS_KEY.format(event=yoy.id)) == cooling
    )  # neither count nor timestamp moved
    due_marker = ctx.store.kv_get(us.BLS_MISS_KEY.format(event=mm.id))
    assert due_marker is not None and due_marker["misses"] == 1  # the event that was checked is recorded
