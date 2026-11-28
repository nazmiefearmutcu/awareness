"""SEC daily-index IPO pipeline: parsing, stage transitions, collector walk (real trimmed index fixtures, no network)."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from awareness.markets.calendar.corporate import corp_event_id
from awareness.markets.calendar.sec_ipo import (
    Deal,
    IndexRow,
    SecIpoCollector,
    advance,
    daily_index_url,
    expire_stale,
    is_excluded_name,
    is_spac_name,
    load_deals,
    parse_daily_index,
)
from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import FetchError, FetchResult, HostCoolingDown
from awareness.markets.store import MarketsStore

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)  # a Sunday
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "v2" / "sec_ipo"
FETCHED = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
LAST_DAY_KEY = "sec_ipo.last_day"


def _read(day: str) -> str:
    return (FIXTURES / f"form.{day}.idx").read_bytes().decode("utf-8")


class FakeFetcher:
    """Serves trimmed index fixtures. Days without a fixture answer 403 (no file), as EDGAR does."""

    def __init__(self, days: dict[str, bytes | int | Exception] | None = None) -> None:
        self.days: dict[str, bytes | int | Exception] = dict(days or {})
        self.calls: list[str] = []

    async def get(self, url: str, **kwargs: object) -> FetchResult:
        assert kwargs.get("profile") == "sec"
        assert kwargs.get("guard_scope") == "sec-daily-index"
        self.calls.append(url)
        match = re.search(r"form\.(\d{8})\.idx$", url)
        assert match, url
        value: bytes | int | Exception = self.days.get(match.group(1), 403)
        if isinstance(value, Exception):
            raise value
        if isinstance(value, int):
            raise FetchError(url, value, "refused")
        return FetchResult(url=url, status=200, content=value, headers={}, fetched_at=FETCHED)


def test_holiday_forbidden_body_is_access_denied_xml() -> None:
    body = (FIXTURES / "form.20261126.forbidden.xml").read_text(encoding="utf-8")
    assert "AccessDenied" in body
    assert parse_daily_index(body) == []


def _fixture_days(*extra: tuple[str, bytes | int | Exception]) -> dict[str, bytes | int | Exception]:
    days: dict[str, bytes | int | Exception] = {
        p.name.split(".")[1]: p.read_bytes() for p in sorted(FIXTURES.glob("form.*.idx"))
    }
    for day, value in extra:
        days[day] = value
    return days


@pytest.fixture
def make_ctx(tmp_path: Path) -> Iterator[object]:
    stores: list[MarketsStore] = []

    def factory(fetcher: FakeFetcher, now: datetime = NOW, tickers: bool = True) -> CollectorContext:
        settings = MarketsSettings(
            data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon"
        )
        if tickers:  # test-only ticker reference, not provider data
            settings.ref_dir.mkdir(parents=True, exist_ok=True)
            payload = {"0": {"cik_str": 2013320, "ticker": "ZZTEST", "title": "Test Issuer One"}}
            (settings.ref_dir / "company_tickers.json").write_text(json.dumps(payload), encoding="utf-8")
        store = MarketsStore(tmp_path / f"m{len(stores)}.sqlite")
        stores.append(store)
        return CollectorContext(
            settings=settings,
            store=store,
            http=fetcher,
            registry=None,
            now=lambda: now,  # type: ignore[arg-type]
        )

    yield factory
    for store in stores:
        store.close()


def _rows_for(day: str) -> list[IndexRow]:
    return parse_daily_index(_read(day))


def _apply_days(days: list[str]) -> dict[int, Deal]:
    deals: dict[int, Deal] = {}
    for day in days:
        for row in sorted(_rows_for(day), key=lambda r: 0 if r.form in ("S-1", "F-1") else 1):
            advance(deals, row)
    return deals


# ── parsing ───────────────────────────────────────────────────────────────────


def test_parse_real_fixture_fields() -> None:
    rows = _rows_for("20261119")
    anthropic = [r for r in rows if r.cik == 2130357]
    assert len(anthropic) == 1
    row = anthropic[0]
    assert row.form == "424B4"
    assert row.company == "Anthropic, PBC"
    assert row.filed == date(2026, 11, 19)
    assert row.url == "https://www.sec.gov/Archives/edgar/data/2130357/0001628280-26-074944.txt"
    assert {r.form for r in rows} <= {"S-1", "F-1", "S-1/A", "F-1/A", "424B4", "424B1", "RW"}


def test_parse_keeps_full_company_names_and_drops_unrelated_forms() -> None:
    rows = _rows_for("20261105")
    kartoon = [r for r in rows if r.cik == 2160422]
    assert {r.company for r in kartoon} == {"Kartoon Studios Acquisition Corp"}
    assert len(_rows_for("20261102")) == 7  # the 6 unrelated rows in that fixture are not tracked


def test_rw_wd_is_not_a_registration_withdrawal() -> None:
    assert [r for r in _rows_for("20261124") if r.cik == 1425627] == []
    assert "RW WD" in _read("20261124")


def test_rw_withdrawal_for_company_named_wd_is_kept() -> None:
    text = (
        "Description:  Daily Index\n"
        "Form Type   Company Name      CIK\n"
        "---------------------------------\n"
        "RW  WD Partners Inc                 1999001     20261110    edgar/data/1999001/x.txt\n"
        "RW WD            Acme Corp          1999002     20261110    edgar/data/1999002/y.txt\n"
    )
    rows = parse_daily_index(text)
    assert [(r.form, r.company, r.cik) for r in rows] == [("RW", "WD Partners Inc", 1999001)]


def test_parse_ignores_header_and_malformed_lines() -> None:
    text = (
        "Description:  Daily Index\n"
        "Form Type   Company Name      CIK\n"
        "---------------------------------\n"
        "S-1         Good Corp          1234     20261102    edgar/data/1234/a.txt\n"
        "S-1         Bad Date Corp      1235     2026110X    edgar/data/1235/b.txt\n"
        "S-1         Bad Cik Corp       ABC      20261102    edgar/data/1/c.txt\n"
        "garbage line\n"
        "\n"
        "424B4       Priced Corp        1236     20261103    edgar/data/1236/d.txt\n"
        "10-K        Not Tracked Corp   1237     20261103    edgar/data/1237/e.txt\n"
    )
    rows = parse_daily_index(text)
    assert [(r.form, r.cik) for r in rows] == [("S-1", 1234), ("424B4", 1236)]
    assert rows[0].url == "https://www.sec.gov/Archives/edgar/data/1234/a.txt"


def test_daily_index_url() -> None:
    assert (
        daily_index_url(date(2026, 11, 19))
        == "https://www.sec.gov/Archives/edgar/daily-index/2026/QTR4/form.20261119.idx"
    )


def test_spac_and_exclusion_name_rules() -> None:
    assert is_spac_name("Kartoon Studios Acquisition Corp")
    assert is_spac_name("Some Holdings Acquisition Corporation")
    assert not is_spac_name("Churchill Capital Corp XIV")  # not an "Acquisition Corp" name; flag stays False
    assert is_excluded_name("HC CAPITAL TRUST")
    assert is_excluded_name("Bitwise Aptos ETF")
    assert is_excluded_name("Some Income Fund")
    assert not is_excluded_name("Fundamental Labs Inc")


# ── stage transitions ────────────────────────────────────────────────────────


def test_stage_transitions_across_days() -> None:
    deals = _apply_days(
        [
            "20261102",
            "20261103",
            "20261104",
            "20261105",
            "20261116",
            "20261118",
            "20261119",
            "20261120",
            "20261123",
            "20261124",
        ]
    )

    eastern = deals[2013320]
    assert eastern.stage == "priced"
    assert eastern.first_filed == date(2026, 11, 2)
    assert eastern.stage_date == date(2026, 11, 19)
    assert eastern.event_id == corp_event_id("ipo", None, date(2026, 11, 2), "cik:2013320")

    fitness = deals[2023796]
    assert (fitness.stage, fitness.stage_date) == ("priced", date(2026, 11, 20))

    medline = deals[2046386]
    assert (medline.stage, medline.first_filed, medline.stage_date) == (
        "priced",
        date(2026, 11, 16),
        date(2026, 11, 19),
    )

    yesway = deals[1859836]
    assert (yesway.stage, yesway.stage_date) == ("priced", date(2026, 11, 23))


def test_orphan_amendment_and_its_pricing_open_no_deal() -> None:
    # Anthropic: S-1/A on 11-02 with the original filed before the window, then 424B4 on 11-19. The amendment
    # date must not be presented as a filing date, so no deal (and no calendar event) is opened.
    deals = _apply_days(["20261102", "20261119"])
    assert 2130357 not in deals


def test_amendment_without_original_opens_no_deal() -> None:
    row = IndexRow(
        form="S-1/A", company="Example Holdings Inc", cik=999001, filed=date(2026, 11, 5), file_name="x"
    )
    deals: dict[int, Deal] = {}
    assert advance(deals, row) is None
    assert deals == {}
    assert advance(deals, IndexRow("RW", "Example Holdings Inc", 999001, date(2026, 11, 9), "z")) is None


def test_withdrawal_after_amendment_only_deal_is_not_tracked() -> None:
    deals = _apply_days(["20261105", "20261123", "20261124"])
    assert 1425627 not in deals  # SOBR: S-1/A and RW only, original not in the window


def test_non_ipo_pricing_is_skipped() -> None:
    deals = _apply_days(["20261104", "20261105"])
    assert 2148593 not in deals  # OHB Pediatrics 424B4 with no tracked registration
    assert 28385 not in deals  # DTE Electric 424B1 (debt shelf)
    assert 2151176 not in deals


def test_pricing_requires_registration_within_365_days() -> None:
    old = Deal(
        cik=5,
        event_id="e",
        company="Old Filer Inc",
        first_filed=date(2025, 11, 1),
        stage="filed",
        stage_date=date(2025, 11, 1),
        form="S-1",
        filing_url="u",
    )
    deals = {5: old}
    row = IndexRow(form="424B4", company="Old Filer Inc", cik=5, filed=date(2026, 11, 19), file_name="f")
    assert advance(deals, row) is None
    assert old.stage == "filed"


def test_withdrawal_needs_pending_filing_and_registration_after_pricing_is_new_deal() -> None:
    assert advance({}, IndexRow("RW", "IDACORP INC", 1057877, date(2026, 11, 3), "f")) is None
    deals = _apply_days(["20261102", "20261119"])
    assert deals[2013320].stage == "priced"
    rw = IndexRow("RW", "Eastern International Ltd.", 2013320, date(2026, 11, 25), "f")
    assert advance(deals, rw) is None  # a priced deal cannot be withdrawn
    again = IndexRow("S-1", "Eastern International Ltd.", 2013320, date(2026, 12, 1), "f")
    new = advance(deals, again)
    assert new is not None and new.stage == "filed" and new.first_filed == date(2026, 12, 1)


def test_excluded_names_never_become_deals() -> None:
    deals = _apply_days(["20261119", "20261120"])
    names = {d.company for d in deals.values()}
    assert not any("ETF" in n or "TRUST" in n.upper() for n in names)
    assert all(not is_excluded_name(n) for n in names)


def test_new_registration_supersedes_stale_pending_deal_and_pricing_follows() -> None:
    deals: dict[int, Deal] = {}
    closed: list[Deal] = []
    assert advance(deals, IndexRow("S-1", "Old Filer Inc", 6, date(2025, 1, 10), "f1")) is not None
    created = advance(deals, IndexRow("S-1", "Old Filer Inc", 6, date(2026, 6, 1), "f2"), closed)
    assert created is not None and created.first_filed == date(2026, 6, 1)
    assert [(c.first_filed, c.stage, c.closed_reason) for c in closed] == [
        (date(2025, 1, 10), "closed", "superseded")
    ]
    priced = advance(deals, IndexRow("424B4", "Old Filer Inc", 6, date(2026, 7, 1), "f3"))
    assert priced is not None and priced.stage == "priced" and priced.stage_date == date(2026, 7, 1)


def test_pending_deal_older_than_lookback_is_closed_stale() -> None:
    deals: dict[int, Deal] = {}
    advance(deals, IndexRow("S-1", "Lapsed Corp", 7, date(2025, 1, 10), "f"))
    assert expire_stale(deals, date(2026, 1, 10)) == []  # exactly 365 days: still pending
    closed = expire_stale(deals, date(2026, 1, 11))
    assert [(d.cik, d.stage, d.closed_reason) for d in closed] == [(7, "closed", "stale")]
    assert expire_stale(deals, date(2026, 2, 1)) == []  # already closed
    assert advance(deals, IndexRow("424B4", "Lapsed Corp", 7, date(2026, 7, 1), "g")) is None


def test_registration_is_idempotent_while_filed() -> None:
    row = IndexRow("F-1", "Eastern International Ltd.", 2013320, date(2026, 11, 2), "f")
    deals: dict[int, Deal] = {}
    assert advance(deals, row) is not None
    assert (
        advance(deals, IndexRow("F-1", "Eastern International Ltd.", 2013320, date(2026, 11, 9), "f")) is None
    )
    assert deals[2013320].first_filed == date(2026, 11, 2)


# ── collector ────────────────────────────────────────────────────────────────


def _weekdays(start: date, end: date) -> int:
    return sum(1 for i in range((end - start).days + 1) if (start + timedelta(days=i)).weekday() < 5)


@pytest.mark.asyncio
async def test_collector_walks_fixture_days_and_writes_stage_events(make_ctx) -> None:
    fetcher = FakeFetcher(_fixture_days())
    ctx = make_ctx(fetcher)
    ctx.store.kv_set(LAST_DAY_KEY, "2026-11-01")

    result = await SecIpoCollector().run(ctx)

    assert result.items > 0
    assert ctx.store.kv_get(LAST_DAY_KEY) == "2026-11-29"  # weekend 11-28/29 processed without requests
    assert not any(
        f"form.{d}.idx" in url
        for url in fetcher.calls
        for d in ("20261107", "20261108", "20261128", "20261129")
    )
    assert any(
        "form.20261126.idx" in url for url in fetcher.calls
    )  # Thanksgiving: requested, 403, not a failure
    assert not [n for n in result.notes if "failed" in n]

    eastern = ctx.store.get_corp(corp_event_id("ipo", None, date(2026, 11, 2), "cik:2013320"))
    assert eastern is not None
    assert eastern.type == "ipo"
    assert eastern.status == "priced"
    assert eastern.date == date(2026, 11, 19)  # stage date
    assert eastern.symbol == "ZZTEST"
    assert eastern.company == "Eastern International Ltd."
    assert eastern.fields["cik"] == 2013320
    assert eastern.fields["form"] == "424B4"
    assert eastern.fields["spac"] is False
    assert eastern.fields["first_filed"] == "2026-11-02"
    assert eastern.fields["listed_issuer"] is True  # present in the ticker reference
    assert eastern.sources and eastern.sources[0].provider == "sec"
    assert (
        eastern.sources[0].url == "https://www.sec.gov/Archives/edgar/data/2013320/0001493152-26-053278.txt"
    )
    assert eastern.sources[0].fetched_at == FETCHED

    kartoon = ctx.store.get_corp(corp_event_id("ipo", None, date(2026, 11, 5), "cik:2160422"))
    assert kartoon is not None and kartoon.fields["spac"] is True and kartoon.symbol is None
    assert kartoon.fields["listed_issuer"] is False
    assert kartoon.status == "filed"


@pytest.mark.asyncio
async def test_rerun_is_idempotent(make_ctx) -> None:
    fetcher = FakeFetcher(_fixture_days())
    ctx = make_ctx(fetcher)
    ctx.store.kv_set(LAST_DAY_KEY, "2026-11-01")
    await SecIpoCollector().run(ctx)
    before = {d.cik: d.to_dict() for d in load_deals(ctx.store).values()}
    ctx.store.kv_set(LAST_DAY_KEY, "2026-11-01")
    await SecIpoCollector().run(ctx)
    assert {d.cik: d.to_dict() for d in load_deals(ctx.store).values()} == before


@pytest.mark.asyncio
async def test_capped_run_resumes_from_last_day(make_ctx) -> None:
    fetcher = FakeFetcher(_fixture_days())
    ctx = make_ctx(fetcher)
    ctx.store.kv_set(LAST_DAY_KEY, "2026-11-01")

    await SecIpoCollector(max_days_per_run=5).run(ctx)
    assert ctx.store.kv_get(LAST_DAY_KEY) == "2026-11-06"
    eastern = ctx.store.get_corp(corp_event_id("ipo", None, date(2026, 11, 2), "cik:2013320"))
    assert eastern is not None and eastern.status == "filed"  # its 424B4 (11-19) is not processed yet

    await SecIpoCollector(max_days_per_run=5).run(ctx)
    assert ctx.store.kv_get(LAST_DAY_KEY) == "2026-11-11"
    await SecIpoCollector().run(ctx)
    assert ctx.store.kv_get(LAST_DAY_KEY) == "2026-11-29"
    eastern = ctx.store.get_corp(corp_event_id("ipo", None, date(2026, 11, 2), "cik:2013320"))
    assert eastern is not None and eastern.status == "priced"


@pytest.mark.asyncio
async def test_first_run_backfill_is_capped_at_thirty_days(make_ctx) -> None:
    fetcher = FakeFetcher({})
    ctx = make_ctx(fetcher)
    collector = SecIpoCollector()
    assert (collector.name, collector.interval_s, collector.lock_group) == ("corp.sec_ipo", 6 * 3600, "corp")
    await collector.run(ctx)
    start = NOW.date() - timedelta(days=120)
    first_window_end = start + timedelta(days=29)
    assert len(fetcher.calls) == _weekdays(start, first_window_end)
    assert ctx.store.kv_get(LAST_DAY_KEY) == first_window_end.isoformat()


@pytest.mark.asyncio
async def test_today_not_yet_published_is_retried_next_run(make_ctx) -> None:
    fetcher = FakeFetcher(_fixture_days())
    now = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)  # Friday, no index fixture for today
    ctx = make_ctx(fetcher, now=now)
    ctx.store.kv_set(LAST_DAY_KEY, "2026-11-25")
    await SecIpoCollector().run(ctx)
    assert ctx.store.kv_get(LAST_DAY_KEY) == "2026-11-26"  # 11-26 is a holiday 403; 11-27 stays pending


@pytest.mark.asyncio
async def test_cooling_down_host_on_first_request_raises(make_ctx) -> None:
    fetcher = FakeFetcher(
        {"20261102": HostCoolingDown("u", "www.sec.gov", NOW, "3 consecutive 403 refusals")}
    )
    ctx = make_ctx(fetcher)
    ctx.store.kv_set(LAST_DAY_KEY, "2026-11-01")
    with pytest.raises(FetchError):
        await SecIpoCollector().run(ctx)
    assert ctx.store.kv_get(LAST_DAY_KEY) == "2026-11-01"


@pytest.mark.asyncio
async def test_server_error_mid_window_stops_and_notes(make_ctx) -> None:
    fetcher = FakeFetcher(_fixture_days(("20261104", 500)))
    ctx = make_ctx(fetcher)
    ctx.store.kv_set(LAST_DAY_KEY, "2026-11-01")
    result = await SecIpoCollector().run(ctx)
    assert any("2026-11-04" in n and "failed" in n for n in result.notes)
    assert ctx.store.kv_get(LAST_DAY_KEY) == "2026-11-03"
    assert not any("20261105" in url for url in fetcher.calls)


@pytest.mark.asyncio
async def test_failure_on_first_day_raises_for_health(make_ctx) -> None:
    fetcher = FakeFetcher(_fixture_days(("20261102", 503)))
    ctx = make_ctx(fetcher)
    ctx.store.kv_set(LAST_DAY_KEY, "2026-11-01")
    with pytest.raises(FetchError):
        await SecIpoCollector().run(ctx)


@pytest.mark.asyncio
async def test_symbol_stays_none_without_ticker_reference(make_ctx) -> None:
    fetcher = FakeFetcher(_fixture_days())
    ctx = make_ctx(fetcher, tickers=False)
    ctx.store.kv_set(LAST_DAY_KEY, "2026-11-01")
    await SecIpoCollector().run(ctx)
    eastern = ctx.store.get_corp(corp_event_id("ipo", None, date(2026, 11, 2), "cik:2013320"))
    assert eastern is not None and eastern.symbol is None
