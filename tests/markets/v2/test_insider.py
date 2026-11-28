"""Insider transactions (SEC Form 4): parsing, open-market netting, aggregation, summary and the collector.

Fixtures are real SEC payloads under tests/markets/fixtures/v2/insider (captured 2026-11-29). Tests never touch
the network; the collector runs against a fake fetcher that serves those fixtures by URL.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

import awareness.markets.sentiment.insider as insider_module
from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import FetchError, FetchResult
from awareness.markets.models import CorpEvent, ProviderRef
from awareness.markets.ref.sec_tickers import SecIssuer
from awareness.markets.sentiment.insider import (
    Form4,
    InsiderForm4Collector,
    OpenRow,
    Owner,
    SubmissionRow,
    aggregate_points,
    filing_url,
    insider_summary,
    merge_point,
    parse_form4,
    parse_submission_rows,
    raw_document_name,
    row_key,
    scope_plan,
    scope_symbols,
    select_pending,
)
from awareness.markets.store import MarketsStore

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "v2" / "insider"
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
FETCHED = datetime(2026, 11, 29, 11, 0, tzinfo=UTC)

BRK_CIK = 1067983
META_CIK = 1326801
DVA_CIK = 927066
BRK_PURCHASE = "0001193125-26-463989"
BRK_DVA_FILING = "0001193125-26-438090"
META_SALE = "0000950103-26-017900"
META_OPTION = "0000950103-26-017707"


def _read(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _form(name: str, accession: str) -> Form4:
    return parse_form4(
        _read(name), accession=accession, url=f"https://www.sec.gov/x/{accession}.xml", fetched_at=FETCHED
    )


def _purchase() -> Form4:
    return _form("form4_brkb_purchase_0001193125-26-463989.xml", BRK_PURCHASE)


def _sale() -> Form4:
    return _form(f"form4_meta_sale_{META_SALE}.xml", META_SALE)


def _option() -> Form4:
    return _form(f"form4_meta_option_exercise_{META_OPTION}.xml", META_OPTION)


# ── document paths ─────────────────────────────────────────────────────────


def test_raw_document_name_drops_the_xsl_folder() -> None:
    assert raw_document_name("xslF345X06/ownership.xml") == "ownership.xml"
    assert raw_document_name("xslF345X05/wk-form4_1795470863.xml") == "wk-form4_1795470863.xml"


def test_raw_document_name_keeps_plain_names_and_rejects_blank() -> None:
    assert raw_document_name("wk-form4.xml") == "wk-form4.xml"
    assert raw_document_name("") is None
    assert raw_document_name("   ") is None
    assert raw_document_name(None) is None


def test_filing_url_points_at_the_raw_xml_under_the_unpadded_cik() -> None:
    url = filing_url(BRK_CIK, BRK_PURCHASE, "xslF345X06/ownership.xml")
    assert url == "https://www.sec.gov/Archives/edgar/data/1067983/000119312526463989/ownership.xml"
    assert filing_url(BRK_CIK, BRK_PURCHASE, None) is None


# ── parsing ────────────────────────────────────────────────────────────────


def test_purchase_fixture_yields_two_open_market_buys_with_prices() -> None:
    form = _purchase()
    assert form.issuer_cik == BRK_CIK
    assert form.owners == (Owner(name="O'Sullivan Michael J.", role="officer"),)
    assert form.rows == (
        OpenRow(tx_date=date(2026, 11, 12), code="P", shares=54.0, price=593.75),
        OpenRow(tx_date=date(2026, 11, 12), code="P", shares=367.0, price=594.40),
    )
    assert form.notes == ()


def test_sale_fixture_yields_the_sale_with_officer_title() -> None:
    form = _sale()
    assert form.issuer_cik == META_CIK
    assert form.owners == (Owner(name="Bosworth Andrew", role="Chief Technology Officer"),)
    assert [(r.code, r.tx_date, r.shares, r.price) for r in form.rows] == [
        ("S", date(2026, 11, 17), 7847.0, 625.0)
    ]


def test_option_exercise_keeps_non_derivative_codes_only() -> None:
    form = _option()
    codes = [row.code for row in form.rows]
    # The fixture also has a derivativeTable with option-series rows; those must not appear.
    assert codes == ["M", "M", "M", "M", "F"]
    assert form.owners == (Owner(name="Anderson Aaron", role="Chief Accounting Officer"),)


def test_filing_for_another_issuer_reports_that_issuer_cik() -> None:
    form = _form("form4_brkb_reporting_owner_only_dva_0001193125-26-438090.xml", BRK_DVA_FILING)
    assert form.issuer_cik == DVA_CIK


def test_rows_missing_code_date_or_shares_are_skipped_with_a_note() -> None:
    xml = b"""<?xml version="1.0"?>
<ownershipDocument>
  <issuer><issuerCik>0000000042</issuerCik></issuer>
  <reportingOwner><reportingOwnerId><rptOwnerName>Doe Jane</rptOwnerName></reportingOwnerId></reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-11-10</value></transactionDate>
      <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
      <transactionAmounts><transactionShares><value></value></transactionShares></transactionAmounts>
    </nonDerivativeTransaction>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-11-10</value></transactionDate>
      <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>100</value></transactionShares>
        <transactionPricePerShare><value></value></transactionPricePerShare>
      </transactionAmounts>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
</ownershipDocument>"""
    form = parse_form4(xml, accession="0000000042-26-000001", url="u", fetched_at=FETCHED)
    assert form.rows == (OpenRow(tx_date=date(2026, 11, 10), code="S", shares=100.0, price=None),)
    assert len(form.notes) == 1
    assert form.owners == (Owner(name="Doe Jane", role=None),)


def test_malformed_xml_and_non_form4_documents_raise() -> None:
    with pytest.raises(ValueError):
        parse_form4(b"<ownershipDocument>", accession="a", url="u", fetched_at=FETCHED)
    with pytest.raises(ValueError):
        parse_form4(b"<html><body>Access denied</body></html>", accession="a", url="u", fetched_at=FETCHED)


# ── aggregation and netting ────────────────────────────────────────────────


def test_purchase_day_becomes_one_point_with_totals_and_provenance() -> None:
    points = aggregate_points("BRK-B", [_purchase()])
    assert len(points) == 1
    point = points[0]
    assert point.indicator == "insider.tx:BRK-B"
    assert point.ts == datetime(2026, 11, 12, tzinfo=UTC)
    assert point.value == 421.0
    assert point.meta["buy_shares"] == 421.0
    assert point.meta["sell_shares"] == 0.0
    assert point.meta["buy_value_usd"] == pytest.approx(54 * 593.75 + 367 * 594.40)
    assert point.meta["sell_value_usd"] is None
    assert point.meta["buy_count"] == 2
    assert point.meta["filings"] == [BRK_PURCHASE]
    assert point.meta["insiders"] == [{"name": "O'Sullivan Michael J.", "role": "officer"}]
    assert point.meta["other_codes"] == {}
    assert point.source == ProviderRef(
        provider="sec",
        url=_purchase().url,
        fetched_at=FETCHED,
    )


def test_option_exercise_alone_produces_no_point() -> None:
    assert aggregate_points("META", [_option()]) == []


def test_buys_are_netted_against_sales_on_the_same_day() -> None:
    buy = replace(_purchase(), rows=(OpenRow(date(2026, 11, 12), "P", 100.0, 10.0),))
    sell = replace(
        _purchase(),
        accession="0000000001-26-000002",
        rows=(OpenRow(date(2026, 11, 12), "S", 40.0, 12.0),),
        owners=(Owner(name="Other Person", role="director"),),
    )
    (point,) = aggregate_points("XYZ", [buy, sell])
    assert point.value == 60.0
    assert point.meta["buy_shares"] == 100.0
    assert point.meta["sell_shares"] == 40.0
    assert point.meta["buy_value_usd"] == 1000.0
    assert point.meta["sell_value_usd"] == 480.0
    assert point.meta["filings"] == [BRK_PURCHASE, "0000000001-26-000002"]
    assert {"name": "Other Person", "role": "director"} in point.meta["insiders"]


def test_other_codes_are_counted_on_an_open_market_day_but_not_netted() -> None:
    base = _option()
    day = date(2026, 11, 15)
    mixed = replace(
        base,
        rows=(
            OpenRow(day, "M", 1000.0, 0.0),
            OpenRow(day, "F", 300.0, 641.69),
            OpenRow(day, "S", 200.0, 640.0),
        ),
    )
    (point,) = aggregate_points("META", [mixed])
    assert point.value == -200.0
    assert point.meta["other_codes"] == {"M": 1, "F": 1}


def test_price_missing_on_a_buy_keeps_value_unknown_not_zero() -> None:
    form = replace(_purchase(), rows=(OpenRow(date(2026, 11, 12), "P", 10.0, None),))
    (point,) = aggregate_points("XYZ", [form])
    assert point.meta["buy_value_usd"] is None
    assert point.value == 10.0


def test_merge_point_adds_distinct_filings_for_the_same_day() -> None:
    first = aggregate_points("BRK-B", [_purchase()])[0]
    other_trade = replace(
        _purchase(),
        accession="0000000001-26-000009",
        rows=(OpenRow(date(2026, 11, 12), "P", 100.0, 600.0),),
    )
    later = aggregate_points("BRK-B", [other_trade])[0]
    merged = merge_point(first, later)
    assert merged.value == 521.0
    assert merged.meta["buy_count"] == 3
    assert merged.meta["filings"] == [BRK_PURCHASE, "0000000001-26-000009"]
    assert merged.source == first.source
    assert merge_point(None, later) is later


# ── restatements: a 4/A that repeats an original's rows ────────────────────


def test_amendment_repeating_the_original_rows_adds_nothing() -> None:
    original = _purchase()
    amendment = replace(original, accession="0001193125-26-999002")
    (point,) = aggregate_points("BRK-B", [original, amendment])
    assert point.value == 421.0
    assert point.meta["buy_count"] == 2
    assert point.meta["buy_value_usd"] == pytest.approx(54 * 593.75 + 367 * 594.40)
    assert point.meta["filings"] == [BRK_PURCHASE]


def test_amendment_adds_only_its_new_rows() -> None:
    original = _purchase()
    new_row = OpenRow(date(2026, 11, 13), "P", 10.0, 600.0)
    amendment = replace(
        original,
        accession="0001193125-26-999002",
        rows=(*original.rows, new_row),
    )
    points = aggregate_points("BRK-B", [original, amendment])
    by_day = {p.ts.date(): p for p in points}
    assert by_day[date(2026, 11, 12)].value == 421.0
    assert by_day[date(2026, 11, 13)].value == 10.0
    assert by_day[date(2026, 11, 13)].meta["filings"] == ["0001193125-26-999002"]


def test_rows_already_stored_are_not_counted_again() -> None:
    original = _purchase()
    stored = aggregate_points("BRK-B", [original])[0]
    known = {row_key: BRK_PURCHASE for row_key in (entry["key"] for entry in stored.meta["tx_keys"])}
    amendment = replace(original, accession="0001193125-26-999002")
    assert aggregate_points("BRK-B", [amendment], known=known) == []


def test_repeated_identical_rows_inside_one_filing_both_count() -> None:
    day = date(2026, 11, 12)
    twice = replace(_purchase(), rows=(OpenRow(day, "P", 50.0, 10.0), OpenRow(day, "P", 50.0, 10.0)))
    (point,) = aggregate_points("XYZ", [twice])
    assert point.meta["buy_count"] == 2
    assert point.value == 100.0


def test_row_key_identifies_the_same_transaction_across_filings_of_the_same_owners() -> None:
    row = OpenRow(date(2026, 11, 12), "P", 54.0, 593.75)
    assert row_key(_purchase(), row) == row_key(replace(_purchase(), accession="0001193125-26-999002"), row)
    other_owner = replace(_purchase(), owners=(Owner(name="Someone Else", role=None),))
    assert row_key(_purchase(), row) != row_key(other_owner, row)


# ── summary ────────────────────────────────────────────────────────────────


def test_summary_covers_only_the_requested_window() -> None:
    recent = aggregate_points("BRK-B", [_purchase()])
    old_form = replace(_sale(), rows=(OpenRow(date(2026, 1, 5), "S", 500.0, 100.0),))
    old = aggregate_points("BRK-B", [old_form])
    summary = insider_summary([*recent, *old], days=90, now=NOW)
    assert summary["net_shares"] == 421.0
    assert summary["buyers"] == 1
    assert summary["sellers"] == 0
    assert summary["transactions"] == 2
    assert summary["buy_value_usd"] == pytest.approx(54 * 593.75 + 367 * 594.40)
    assert summary["sell_value_usd"] is None
    assert summary["last_date"] == "2026-11-12"


def test_summary_of_nothing_is_zero_and_undated() -> None:
    summary = insider_summary([], days=90, now=NOW)
    assert summary == {
        "net_shares": 0.0,
        "buy_value_usd": None,
        "sell_value_usd": None,
        "buyers": 0,
        "sellers": 0,
        "transactions": 0,
        "last_date": None,
    }


# ── submissions and selection ──────────────────────────────────────────────


def test_submission_rows_keep_only_form4_and_amendments_in_sec_order() -> None:
    rows = parse_submission_rows(_read("submissions_cik1067983_brk-b.json"))
    assert len(rows) == 21
    assert {row.form for row in rows} <= {"4", "4/A"}
    assert rows[0].filed >= rows[-1].filed  # newest first, as SEC lists them
    assert any(row.accession == BRK_PURCHASE and row.filed == date(2026, 11, 16) for row in rows)


def test_submission_layout_errors_raise() -> None:
    with pytest.raises(ValueError):
        parse_submission_rows(b'{"filings": []}')
    with pytest.raises(ValueError):
        parse_submission_rows(b'{"filings": {"files": []}}')


def _row(index: int, day: int) -> SubmissionRow:
    return SubmissionRow(
        accession=f"0000000000-26-{index:06d}", form="4", filed=date(2026, 11, day), primary=None
    )


def test_select_pending_is_oldest_first_and_capped() -> None:
    rows = [_row(i, 30 - i) for i in range(30)]  # newest first
    pending = select_pending(rows, last_accession=None, since=date(2026, 11, 1), cap=25)
    assert len(pending) == 25
    assert pending[0].filed <= pending[-1].filed
    assert pending[0].accession == rows[29].accession  # oldest in the window comes first


def test_select_pending_after_a_cursor_returns_only_newer_filings() -> None:
    rows = [_row(i, 30 - i) for i in range(10)]
    cursor = rows[6].accession
    pending = select_pending(rows, last_accession=cursor, since=date(2000, 1, 1))
    assert [r.accession for r in pending] == [
        rows[5].accession,
        rows[4].accession,
        rows[3].accession,
        rows[2].accession,
        rows[1].accession,
        rows[0].accession,
    ]


def test_select_pending_falls_back_to_the_window_when_cursor_aged_out() -> None:
    rows = [_row(i, 30 - i) for i in range(5)]
    pending = select_pending(rows, last_accession="0000000000-99-999999", since=date(2026, 11, 28))
    assert {r.accession for r in pending} == {rows[0].accession, rows[1].accession, rows[2].accession}


# ── scope ──────────────────────────────────────────────────────────────────


def _issuers() -> dict[str, SecIssuer]:
    return {
        "AAPL": SecIssuer(cik=320193, ticker="AAPL", title="Apple", rank=0),
        "GOOGL": SecIssuer(cik=1652044, ticker="GOOGL", title="Alphabet", rank=1),
        "GOOG": SecIssuer(cik=1652044, ticker="GOOG", title="Alphabet", rank=2),
        "BRK-B": SecIssuer(cik=BRK_CIK, ticker="BRK-B", title="Berkshire", rank=3),
        "BIGCO": SecIssuer(cik=999, ticker="BIGCO", title="Big", rank=4),
    }


def _earnings(symbol: str, cap: float | None) -> CorpEvent:
    fields: dict[str, Any] = {} if cap is None else {"market_cap": cap}
    return CorpEvent(
        id=f"e-{symbol}",
        type="earnings",
        symbol=symbol,
        company=symbol,
        date=date(2026, 12, 3),
        fields=fields,
    )


def test_scope_is_watchlist_equities_plus_large_caps_with_earnings_nearby() -> None:
    scope = scope_symbols(
        watchlist=["aapl", "SPY", "BTC", "BRK.B", "goog", "googl"],
        earnings=[_earnings("BIGCO", 25e9), _earnings("SMALL", 5e9), _earnings("AAPL", 3e12)],
        issuers=_issuers(),
    )
    # SPY/BTC have no CIK here; BIGCO qualifies on size; GOOG and GOOGL share one CIK (see the collapse test).
    assert scope == ["AAPL", "BRK-B", "GOOG", "BIGCO"]


def test_shared_cik_collapse_is_reported_as_a_pair_not_dropped_silently() -> None:
    symbols, collapses = scope_plan(watchlist=["goog", "googl"], earnings=[], issuers=_issuers())
    assert symbols == ["GOOG"]
    assert collapses == [("GOOGL", "GOOG")]


# ── collector with a fake fetcher ──────────────────────────────────────────


class FakeFetcher:
    """Serves recorded payloads by URL; anything not registered is a refusal (FetchError)."""

    def __init__(self, routes: dict[str, bytes | Exception]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    async def get(self, url: str, **kwargs: Any) -> FetchResult:
        self.calls.append(url)
        route = self.routes.get(url)
        if route is None:
            raise FetchError(url, 404, "not served by fixture")
        if isinstance(route, Exception):
            raise route
        return FetchResult(url=url, status=200, content=route, headers={}, fetched_at=FETCHED)


def _submissions_for_brk(keep: set[str]) -> bytes:
    """The recorded BRK-B submissions with only the rows named in ``keep`` (values untouched)."""
    payload = json.loads(_read("submissions_cik1067983_brk-b.json"))
    recent = payload["filings"]["recent"]
    idx = [i for i, acc in enumerate(recent["accessionNumber"]) if acc in keep]
    trimmed = {key: [value[i] for i in idx] for key, value in recent.items() if isinstance(value, list)}
    payload["filings"]["recent"] = trimmed
    return json.dumps(payload).encode()


def _brk_routes(extra: dict[str, bytes | Exception] | None = None) -> dict[str, bytes | Exception]:
    keep = {BRK_PURCHASE, BRK_DVA_FILING}
    routes: dict[str, bytes | Exception] = {
        "https://data.sec.gov/submissions/CIK0001067983.json": _submissions_for_brk(keep),
        f"https://www.sec.gov/Archives/edgar/data/1067983/{BRK_PURCHASE.replace('-', '')}/ownership.xml": _read(
            "form4_brkb_purchase_0001193125-26-463989.xml"
        ),
        f"https://www.sec.gov/Archives/edgar/data/1067983/{BRK_DVA_FILING.replace('-', '')}/ownership.xml": _read(
            "form4_brkb_reporting_owner_only_dva_0001193125-26-438090.xml"
        ),
    }
    routes.update(extra or {})
    return routes


def _ctx(tmp_path: Path, fetcher: FakeFetcher) -> tuple[CollectorContext, MarketsStore]:
    settings = MarketsSettings(data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon")
    ref = settings.ref_dir
    ref.mkdir(parents=True, exist_ok=True)
    (ref / "company_tickers.json").write_text(
        json.dumps({"0": {"cik_str": BRK_CIK, "ticker": "BRK-B", "title": "Berkshire Hathaway"}}),
        encoding="utf-8",
    )
    store = MarketsStore(tmp_path / "m.sqlite")
    store.set_watchlist(["BRK-B"])
    ctx = CollectorContext(
        settings=settings,
        store=store,
        http=fetcher,  # type: ignore[arg-type]
        registry=None,  # type: ignore[arg-type]
        now=lambda: NOW,
    )
    return ctx, store


async def test_run_stores_the_issuer_purchase_and_ignores_the_reporting_owner_filing(tmp_path: Path) -> None:
    fetcher = FakeFetcher(_brk_routes())
    ctx, store = _ctx(tmp_path, fetcher)

    result = await InsiderForm4Collector().run(ctx)

    assert result.items == 1
    points = store.query_indicator("insider.tx:BRK-B")
    assert [p.ts.date() for p in points] == [date(2026, 11, 12)]
    assert points[0].value == 421.0
    assert store.kv_get("insider.last:1067983") == BRK_PURCHASE
    # Two Form 4 documents were fetched (both listed filings), one submissions document.
    assert len([c for c in fetcher.calls if c.endswith(".xml")]) == 2


async def test_second_run_fetches_only_what_is_newer_than_the_cursor(tmp_path: Path) -> None:
    fetcher = FakeFetcher(_brk_routes())
    ctx, store = _ctx(tmp_path, fetcher)
    await InsiderForm4Collector().run(ctx)
    fetcher.calls.clear()

    result = await InsiderForm4Collector().run(ctx)

    assert result.items == 0
    assert [c for c in fetcher.calls if c.endswith(".xml")] == []
    assert len(store.query_indicator("insider.tx:BRK-B")) == 1  # no double counting


async def test_a_failed_document_stops_the_company_and_is_retried_next_run(tmp_path: Path) -> None:
    flaky_url = (
        f"https://www.sec.gov/Archives/edgar/data/1067983/{BRK_PURCHASE.replace('-', '')}/ownership.xml"
    )
    fetcher = FakeFetcher(_brk_routes({flaky_url: FetchError(flaky_url, 503, "temporarily unavailable")}))
    ctx, store = _ctx(tmp_path, fetcher)

    result = await InsiderForm4Collector().run(ctx)

    assert result.items == 0
    assert any("temporarily unavailable" in note for note in result.notes)
    # The reporting-owner filing (older) was handled; the cursor stops before the failed purchase.
    assert store.kv_get("insider.last:1067983") == BRK_DVA_FILING
    assert store.query_indicator("insider.tx:BRK-B") == []

    fetcher.routes[flaky_url] = _read("form4_brkb_purchase_0001193125-26-463989.xml")
    fetcher.calls.clear()
    retry = await InsiderForm4Collector().run(ctx)
    assert retry.items == 1
    assert store.kv_get("insider.last:1067983") == BRK_PURCHASE


async def test_total_provider_failure_raises_so_health_records_it(tmp_path: Path) -> None:
    submissions = "https://data.sec.gov/submissions/CIK0001067983.json"
    fetcher = FakeFetcher({submissions: FetchError(submissions, 403, "refused")})
    ctx, _store = _ctx(tmp_path, fetcher)

    with pytest.raises(FetchError):
        await InsiderForm4Collector().run(ctx)


async def test_no_scope_is_a_clean_empty_run(tmp_path: Path) -> None:
    fetcher = FakeFetcher({})
    ctx, store = _ctx(tmp_path, fetcher)
    store.set_watchlist(["BTC", "SPY"])

    result = await InsiderForm4Collector().run(ctx)

    assert result.items == 0
    assert fetcher.calls == []


# ── collector: a later filing on a stored day is summed ────────────────────

SAME_DAY_SECOND = (
    "0001193125-26-999001"  # stand-in accession for a second filing on the same transaction date
)
BRK_PURCHASE_URL = (
    f"https://www.sec.gov/Archives/edgar/data/1067983/{BRK_PURCHASE.replace('-', '')}/ownership.xml"
)
SUBMISSIONS_BRK = "https://data.sec.gov/submissions/CIK0001067983.json"
SUBMISSION_KEYS = ("accessionNumber", "form", "filingDate", "primaryDocument")


def _brk_row(accession: str) -> dict[str, str]:
    """One real ``filings.recent`` row of the recorded BRK-B submissions."""
    recent = json.loads(_read("submissions_cik1067983_brk-b.json"))["filings"]["recent"]
    index = recent["accessionNumber"].index(accession)
    return {key: recent[key][index] for key in SUBMISSION_KEYS}


def _submissions_json(rows: list[dict[str, str]]) -> bytes:
    return json.dumps(
        {"filings": {"recent": {key: [row[key] for row in rows] for key in SUBMISSION_KEYS}}}
    ).encode()


def _amendment_xml_with_new_row() -> bytes:
    """The recorded purchase XML plus one extra open-market buy on 2026-11-13 (derived for this test only)."""
    extra = b"""<nonDerivativeTransaction>
            <securityTitle><value>Class B Common Stock</value></securityTitle>
            <transactionDate><value>2026-11-13</value></transactionDate>
            <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
            <transactionAmounts>
                <transactionShares><value>10</value></transactionShares>
                <transactionPricePerShare><value>600.00</value></transactionPricePerShare>
            </transactionAmounts>
        </nonDerivativeTransaction>
        </nonDerivativeTable>"""
    xml = _read("form4_brkb_purchase_0001193125-26-463989.xml")
    assert xml.count(b"</nonDerivativeTable>") == 1
    return xml.replace(b"</nonDerivativeTable>", extra)


async def test_restating_4_a_is_not_counted_twice(tmp_path: Path) -> None:
    original = _brk_row(BRK_PURCHASE)
    amendment = {**original, "accessionNumber": SAME_DAY_SECOND, "form": "4/A"}
    amendment_url = (
        f"https://www.sec.gov/Archives/edgar/data/1067983/{SAME_DAY_SECOND.replace('-', '')}/ownership.xml"
    )
    purchase_xml = _read("form4_brkb_purchase_0001193125-26-463989.xml")
    fetcher = FakeFetcher({SUBMISSIONS_BRK: _submissions_json([original]), BRK_PURCHASE_URL: purchase_xml})
    ctx, store = _ctx(tmp_path, fetcher)
    await InsiderForm4Collector().run(ctx)

    # The 4/A repeats the original's open-market rows, and it is newer than the stored cursor.
    fetcher.routes[SUBMISSIONS_BRK] = _submissions_json([amendment, original])
    fetcher.routes[amendment_url] = purchase_xml
    fetcher.calls.clear()
    result = await InsiderForm4Collector().run(ctx)

    assert result.items == 0  # nothing new was counted
    assert [c for c in fetcher.calls if c.endswith(".xml")] == [amendment_url]
    (point,) = store.query_indicator("insider.tx:BRK-B")
    assert point.value == 421.0
    assert point.meta["buy_count"] == 2
    assert point.meta["filings"] == [BRK_PURCHASE]
    assert store.kv_get("insider.last:1067983") == SAME_DAY_SECOND


async def test_4_a_with_a_new_row_adds_only_that_row(tmp_path: Path) -> None:
    original = _brk_row(BRK_PURCHASE)
    amendment = {**original, "accessionNumber": SAME_DAY_SECOND, "form": "4/A"}
    amendment_url = (
        f"https://www.sec.gov/Archives/edgar/data/1067983/{SAME_DAY_SECOND.replace('-', '')}/ownership.xml"
    )
    fetcher = FakeFetcher(
        {
            SUBMISSIONS_BRK: _submissions_json([original]),
            BRK_PURCHASE_URL: _read("form4_brkb_purchase_0001193125-26-463989.xml"),
        }
    )
    ctx, store = _ctx(tmp_path, fetcher)
    await InsiderForm4Collector().run(ctx)

    fetcher.routes[SUBMISSIONS_BRK] = _submissions_json([amendment, original])
    fetcher.routes[amendment_url] = _amendment_xml_with_new_row()
    result = await InsiderForm4Collector().run(ctx)

    assert result.items == 1
    by_day = {p.ts.date(): p for p in store.query_indicator("insider.tx:BRK-B")}
    assert by_day[date(2026, 11, 12)].value == 421.0  # the restated rows are not added again
    assert by_day[date(2026, 11, 13)].value == 10.0
    assert by_day[date(2026, 11, 13)].meta["filings"] == [SAME_DAY_SECOND]


async def test_shared_cik_symbol_is_reported_and_recorded_as_an_alias(tmp_path: Path) -> None:
    settings = MarketsSettings(data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon")
    settings.ref_dir.mkdir(parents=True, exist_ok=True)
    tickers = {
        "0": {"cik_str": 1652044, "ticker": "GOOG", "title": "Alphabet"},
        "1": {"cik_str": 1652044, "ticker": "GOOGL", "title": "Alphabet"},
    }
    (settings.ref_dir / "company_tickers.json").write_text(json.dumps(tickers), encoding="utf-8")
    store = MarketsStore(tmp_path / "m.sqlite")
    store.set_watchlist(["GOOGL", "GOOG"])
    fetcher = FakeFetcher({"https://data.sec.gov/submissions/CIK0001652044.json": _submissions_json([])})
    ctx = CollectorContext(
        settings=settings,
        store=store,
        http=fetcher,  # type: ignore[arg-type]
        registry=None,  # type: ignore[arg-type]
        now=lambda: NOW,
    )

    result = await InsiderForm4Collector().run(ctx)

    assert any("GOOGL" in note and "GOOG" in note and "every share class" in note for note in result.notes)
    assert store.kv_get("insider.alias:GOOGL") == "GOOG"
    assert fetcher.calls == ["https://data.sec.gov/submissions/CIK0001652044.json"]


# ── collector: company rotation ────────────────────────────────────────────


def _rotation_ctx(tmp_path: Path, count: int) -> tuple[CollectorContext, MarketsStore, FakeFetcher]:
    """``count`` equity issuers on the watchlist, each with an empty submissions list (no filings to fetch)."""
    symbols = [f"SYM{i:02d}" for i in range(count)]
    empty = _submissions_json([])
    fetcher = FakeFetcher(
        {f"https://data.sec.gov/submissions/CIK{2000 + i:010d}.json": empty for i in range(count)}
    )
    settings = MarketsSettings(data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon")
    settings.ref_dir.mkdir(parents=True, exist_ok=True)
    tickers = {
        str(i): {"cik_str": 2000 + i, "ticker": symbol, "title": symbol} for i, symbol in enumerate(symbols)
    }
    (settings.ref_dir / "company_tickers.json").write_text(json.dumps(tickers), encoding="utf-8")
    store = MarketsStore(tmp_path / "m.sqlite")
    store.set_watchlist(symbols)
    ctx = CollectorContext(
        settings=settings,
        store=store,
        http=fetcher,  # type: ignore[arg-type]
        registry=None,  # type: ignore[arg-type]
        now=lambda: NOW,
    )
    return ctx, store, fetcher


def _ciks_fetched(fetcher: FakeFetcher) -> list[int]:
    """CIKs of the submissions documents fetched since the last clear, in call order."""
    return [int(url.split("CIK")[1][:10]) for url in fetcher.calls if url.endswith(".json")]


async def test_rotation_covers_the_real_cap_per_run_and_advances_the_cursor(tmp_path: Path) -> None:
    ctx, store, fetcher = _rotation_ctx(tmp_path, 45)  # 45 in scope, cap 40 per run

    await InsiderForm4Collector().run(ctx)
    assert _ciks_fetched(fetcher) == [2000 + i for i in range(40)]
    assert store.kv_get("insider.cursor") == 40

    fetcher.calls.clear()
    await InsiderForm4Collector().run(ctx)
    # Second slice: 40..44, then wraps to 0..34 (40 companies in total).
    assert _ciks_fetched(fetcher) == [2000 + i for i in [*range(40, 45), *range(0, 35)]]
    assert store.kv_get("insider.cursor") == 35


async def test_rotation_wraps_back_to_zero_after_the_last_company(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(insider_module, "MAX_COMPANIES_PER_RUN", 3)
    ctx, store, fetcher = _rotation_ctx(tmp_path, 6)

    await InsiderForm4Collector().run(ctx)
    assert _ciks_fetched(fetcher) == [2000, 2001, 2002]
    assert store.kv_get("insider.cursor") == 3

    fetcher.calls.clear()
    await InsiderForm4Collector().run(ctx)
    assert _ciks_fetched(fetcher) == [2003, 2004, 2005]
    assert store.kv_get("insider.cursor") == 0  # the last company was reached; the next run starts over

    fetcher.calls.clear()
    await InsiderForm4Collector().run(ctx)
    assert _ciks_fetched(fetcher) == [2000, 2001, 2002]
    assert store.kv_get("insider.cursor") == 3
