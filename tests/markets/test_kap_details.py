"""KAP dividend and bonus-issue events read from the disclosure detail pages.

The fixtures are real detail pages, decoded from their Next.js payload and trimmed to the action
section: ``kap_detail_dividend_zero`` (GOLDA, 2025 dividend, nothing paid), ``kap_detail_dividend_proposal``
(ALBTN, dividend proposal, nothing paid) and ``kap_detail_capital_action`` (ATA, capital increase with no
bonus issue). Tests that need a paid dividend or a bonus issue derive the page from those fixtures by
writing the value in, and say so in their names.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from awareness.markets.calendar.kap import (
    BACKFILL_MARKER,
    DETAIL_KEY,
    DETAIL_RETRY,
    KAP_DISCLOSURE_URL,
    SWEEP_CLEAN_KEY,
    KapDisclosuresCollector,
    corporate_action_events,
    detail_kind,
    page_html,
    parse_kap_detail,
    parse_kap_disclosures,
)
from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import FetchError, FetchResult
from awareness.markets.sources.registry import PublisherRegistry
from awareness.markets.store import MarketsStore

NOW = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)
GOLDA_INDEX = 1697703
DIVIDEND_SUBJECT = "Kar Payı Dağıtım İşlemlerine İlişkin Bildirim"
CAPITAL_SUBJECT = "Sermaye Artırımı veya Azaltımı Bildirimi"


@pytest.fixture()
def dividend_zero(fixture_bytes: Callable[[str], bytes]) -> str:
    return fixture_bytes("kap_detail_dividend_zero.html").decode("utf-8")


@pytest.fixture()
def dividend_proposal(fixture_bytes: Callable[[str], bytes]) -> str:
    return fixture_bytes("kap_detail_dividend_proposal.html").decode("utf-8")


@pytest.fixture()
def capital_action(fixture_bytes: Callable[[str], bytes]) -> str:
    return fixture_bytes("kap_detail_capital_action.html").decode("utf-8")


def _record(index: int, code: str, subject: str) -> dict[str, Any]:
    return {
        "disclosureIndex": index,
        "stockCodes": code,
        "kapTitle": f"{code} A.Ş.",
        "subject": subject,
        "summary": "",
        "disclosureClass": "ODA",
        "disclosureCategory": "STT",
        "publishDate": "12.11.2026 10:00:00",
        "isLate": False,
        "attachmentCount": 1,
    }


class DetailFetcher:
    """Stands in for ``Fetcher``: canned criteria list for POST, canned detail page (or error) for GET."""

    def __init__(self, listing: list[dict[str, Any]], page: str | None = None, error: Exception | None = None) -> None:
        self.listing = json.dumps(listing).encode("utf-8")
        self.page = page
        self.error = error
        self.gets: list[str] = []
        self.post_profiles: list[str] = []

    async def post_json(self, url: str, *, json_body: Any, profile: str = "bot", headers: Any = None, **_: Any) -> FetchResult:
        self.post_profiles.append(profile)
        return FetchResult(url=url, status=200, content=self.listing, headers={}, fetched_at=NOW)

    async def get(self, url: str, *, profile: str = "bot", headers: Any = None, **_: Any) -> FetchResult:
        self.gets.append(url)
        if self.error is not None:
            raise self.error
        assert self.page is not None
        return FetchResult(url=url, status=200, content=self.page.encode("utf-8"), headers={}, fetched_at=NOW)


def _ctx(settings: MarketsSettings, store: MarketsStore, http: Any, now: datetime = NOW) -> CollectorContext:
    return CollectorContext(settings=settings, store=store, http=http, registry=PublisherRegistry([]), now=lambda: now)


def _run(settings: MarketsSettings, store: MarketsStore, http: Any, now: datetime = NOW) -> int:
    store.kv_set(BACKFILL_MARKER, "2026-11-14")  # no backfill: only the listing window is fetched
    return asyncio.run(KapDisclosuresCollector().run(_ctx(settings, store, http, now))).items


def _paid(page: str, pay_day: str = "20.11.2026") -> str:
    """A cash-dividend page: the zero fixture with a 1.2345678 TL gross and net, and a payment date row."""
    body = page.replace("0,0000000", "1,2345678")
    return body + (
        '<div class="bold font14">Nakit Kar Payı Ödeme Tarihi</div></td><td>'
        f'<div class="gwt-HTML control-label lineheight-32px">{pay_day}</div>'
    )


def _bonus(page: str, bonus: str = "100000000", ex_day: str = "12/11/2026") -> str:
    """A bonus-issue page: the capital fixture with the bonus amount and its start date written in."""
    at = page.index("Bedelsiz Artırım Tutarı (TL)")
    page = page[:at] + page[at:].replace(">0<", f">{bonus}<", 1)
    at = page.index("Rights / Bonus Issue Ex-Date") + len("Rights / Bonus Issue Ex-Date")
    return page[:at] + f"</div></td><td><div>{ex_day}</div>" + page[at:]


# ── classification and page reading ──────────────────────────────────────


def test_detail_kind_reads_the_subject_only_and_keeps_fund_reports_out() -> None:
    assert detail_kind(DIVIDEND_SUBJECT) == "dividend"
    assert detail_kind("KAR PAYI DAĞITIM İŞLEMLERİNE İLİŞKİN BİLDİRİM") == "dividend"
    assert detail_kind("Temettü önerisi kabul edilmiştir.") == "dividend"
    assert detail_kind(CAPITAL_SUBJECT) == "capital"
    assert detail_kind("Bedelsiz Sermaye Artırımı Bildirimi") == "capital"
    assert detail_kind("Sermaye Artırımından Elde Edilecek - Edilen Fonun Kullanımına İlişkin Rapor") is None
    assert detail_kind("Finansal Rapor") is None
    assert detail_kind(None) is None


def test_page_html_unpacks_the_next_flight_payload_and_passes_plain_html_through() -> None:
    raw = (
        '<html><script>self.__next_f.push([1,"<div class=\\"bold font14\\">Karar Tarihi</div></td><td>'
        '<div class=\\"x\\">01.02.2026</div>"])</script></html>'
    )
    html = page_html(raw)
    assert "Karar Tarihi" in html and 'class="bold font14"' in html
    assert page_html("<div>plain</div>") == "<div>plain</div>"


# ── dividend pages ───────────────────────────────────────────────────────


def test_dividend_page_reads_meeting_date_and_per_share_cash_from_the_real_fixture(dividend_zero: str) -> None:
    detail = parse_kap_detail(dividend_zero, "dividend")
    assert detail["meeting_date"] == "2026-11-12"
    assert detail["pay_date"] is None and detail["ex_date"] is None
    assert detail["gross_per_share"] == 0.0 and detail["net_per_share"] == 0.0
    assert [g["group"].split(",")[0] for g in detail["groups"]] == ["A Grubu", "B Grubu"]


def test_proposal_page_reads_the_general_meeting_date(dividend_proposal: str) -> None:
    detail = parse_kap_detail(dividend_proposal, "dividend")
    assert detail["meeting_date"] == "2026-12-04"
    assert detail["gross_per_share"] == 0.0 and len(detail["groups"]) == 2


def test_paid_dividend_becomes_a_confirmed_dividend_event_with_the_payment_date(
    dividend_zero: str, markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    http = DetailFetcher([_record(GOLDA_INDEX, "GOLDA", DIVIDEND_SUBJECT)], page=_paid(dividend_zero))
    assert _run(markets_settings, store, http) == 2  # the filing, and the dividend
    (event,) = store.query_corp(date(2026, 11, 1), date(2026, 12, 31), types=["dividend"], symbols=["GOLDA.IS"])
    assert event.status == "confirmed"
    assert event.date == date(2026, 11, 20)
    assert event.fields["amount"] == pytest.approx(1.2345678)
    assert event.fields["net_amount"] == pytest.approx(1.2345678)
    assert event.fields["currency"] == "TRY"
    assert event.fields["pay_date"] == "2026-11-20" and event.fields["ex_date"] is None
    assert event.fields["kap_index"] == GOLDA_INDEX and event.fields["source_kind"] == "kap_dividend"
    assert event.sources[0].provider == "corp.kap_detail"
    assert http.gets == [KAP_DISCLOSURE_URL.format(index=GOLDA_INDEX)]


def test_zero_dividend_and_undated_dividend_keep_only_the_filing(
    dividend_zero: str, dividend_proposal: str, markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    for index, code, page in ((GOLDA_INDEX, "GOLDA", dividend_zero), (1697313, "ALBTN", dividend_proposal)):
        http = DetailFetcher([_record(index, code, DIVIDEND_SUBJECT)], page=page)
        assert _run(markets_settings, store, http) == 1
        assert len(http.gets) == 1  # each disclosure's page is read once
    assert store.query_corp(date(2026, 11, 1), date(2026, 12, 31), types=["dividend", "split"]) == []
    filings = store.query_corp(date(2026, 11, 1), date(2026, 12, 31), types=["filing"])
    assert sorted(e.symbol for e in filings) == ["ALBTN.IS", "GOLDA.IS"]


# ── capital-action pages ─────────────────────────────────────────────────


def test_capital_page_reads_board_date_and_capital_before_and_after(capital_action: str) -> None:
    detail = parse_kap_detail(capital_action, "capital")
    assert detail["board_date"] == "2026-11-11"
    assert detail["bonus_amount"] == 0.0
    assert detail["capital_before"] == 213000000.0 and detail["capital_after"] == 313000000.0
    assert detail["ex_date"] is None  # the page's start date cell is empty


def test_cash_capital_increase_without_bonus_is_not_a_split(
    capital_action: str, markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    http = DetailFetcher([_record(1697421, "ATA", CAPITAL_SUBJECT)], page=capital_action)
    assert _run(markets_settings, store, http) == 1
    assert store.query_corp(date(2026, 11, 1), date(2026, 12, 31), types=["split"]) == []


def test_bonus_issue_becomes_a_confirmed_split_with_the_capital_ratio(
    capital_action: str, markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    # 100,000,000 TL bonus on 213,000,000 TL paid-in capital: 313/213 new shares per share.
    http = DetailFetcher([_record(1697421, "ATA", CAPITAL_SUBJECT)], page=_bonus(capital_action))
    assert _run(markets_settings, store, http) == 2
    (event,) = store.query_corp(date(2026, 11, 1), date(2026, 12, 31), types=["split"], symbols=["ATA.IS"])
    assert event.status == "confirmed"
    assert event.date == date(2026, 11, 12)
    assert event.fields["ratio_first"] == pytest.approx(313 / 213)
    assert event.fields["ratio_second"] == 1.0
    assert event.fields["bonus_amount"] == 100000000.0
    assert event.fields["source_kind"] == "kap_capital"


# ── cache, politeness and failures ───────────────────────────────────────


def test_detail_is_read_once_and_then_served_from_the_store(
    dividend_zero: str, markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    http = DetailFetcher([_record(GOLDA_INDEX, "GOLDA", DIVIDEND_SUBJECT)], page=_paid(dividend_zero))
    _run(markets_settings, store, http)
    _run(markets_settings, store, http, now=NOW + timedelta(minutes=10))
    assert len(http.gets) == 1
    cached = store.kv_get(DETAIL_KEY.format(index=GOLDA_INDEX))
    assert cached["kind"] == "dividend" and cached["pay_date"] == "2026-11-20"
    assert len(store.query_corp(date(2026, 11, 1), date(2026, 12, 31), types=["dividend"])) == 1


def test_failed_detail_keeps_the_filing_and_is_retried_only_after_the_retry_time(
    markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    failing = DetailFetcher([_record(GOLDA_INDEX, "GOLDA", DIVIDEND_SUBJECT)], error=FetchError(KAP_DISCLOSURE_URL, 503, "down"))
    assert _run(markets_settings, store, failing) == 1  # the filing is still stored
    assert len(failing.gets) == 1
    entry = store.kv_get(DETAIL_KEY.format(index=GOLDA_INDEX))
    assert "failed" in entry and "retry_at" in entry

    later = DetailFetcher([_record(GOLDA_INDEX, "GOLDA", DIVIDEND_SUBJECT)], error=FetchError(KAP_DISCLOSURE_URL, 503, "down"))
    _run(markets_settings, store, later, now=NOW + timedelta(hours=1))
    assert later.gets == []  # inside the retry window: not asked again

    _run(markets_settings, store, later, now=NOW + DETAIL_RETRY + timedelta(minutes=1))
    assert len(later.gets) == 1


def test_zero_cash_proposal_page_is_settled_and_read_only_once(
    markets_settings: MarketsSettings, store: MarketsStore, dividend_proposal: str
) -> None:
    # the ALBTN proposal parses to a zero gross: a settled detail entry, not a failure, so never read again
    http = DetailFetcher([_record(GOLDA_INDEX, "GOLDA", DIVIDEND_SUBJECT)], page=dividend_proposal)
    assert _run(markets_settings, store, http) == 1
    entry = store.kv_get(DETAIL_KEY.format(index=GOLDA_INDEX))
    assert entry.get("kind") == "dividend" and "failed" not in entry
    _run(markets_settings, store, http, now=NOW + DETAIL_RETRY * 10)
    _run(markets_settings, store, http, now=NOW + DETAIL_RETRY * 40)
    assert len(http.gets) == 1  # never read again, however long after
    assert len(store.query_corp(date(2026, 11, 1), date(2026, 12, 31), types=["filing"])) == 1


def test_page_with_no_corporate_action_fields_is_settled_as_no_action_and_read_only_once(
    markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    http = DetailFetcher([_record(GOLDA_INDEX, "GOLDA", DIVIDEND_SUBJECT)], page="<html>nothing here</html>")
    assert _run(markets_settings, store, http) == 1
    entry = store.kv_get(DETAIL_KEY.format(index=GOLDA_INDEX))
    assert entry.get("no_action") is True and "failed" not in entry
    _run(markets_settings, store, http, now=NOW + DETAIL_RETRY * 40)
    assert len(http.gets) == 1
    assert len(store.query_corp(date(2026, 11, 1), date(2026, 12, 31), types=["filing"])) == 1


def test_stale_failed_backlog_does_not_starve_a_new_disclosure(
    markets_settings: MarketsSettings, store: MarketsStore, monkeypatch: pytest.MonkeyPatch, dividend_zero: str
) -> None:
    # two older disclosures failed earlier and are due for a retry; the per-run budget allows one read
    monkeypatch.setattr("awareness.markets.calendar.kap.DETAIL_FETCH_LIMIT", 1)
    for stale in (1000001, 1000002):
        store.kv_set(DETAIL_KEY.format(index=stale), {"failed": "503", "retry_at": (NOW - timedelta(hours=1)).isoformat()})
    listing = [_record(1000001, "OLDCO", DIVIDEND_SUBJECT), _record(1000002, "OLDC2", DIVIDEND_SUBJECT), _record(GOLDA_INDEX, "GOLDA", DIVIDEND_SUBJECT)]
    http = DetailFetcher(listing, page=_paid(dividend_zero))
    _run(markets_settings, store, http)
    assert http.gets == [KAP_DISCLOSURE_URL.format(index=GOLDA_INDEX)]  # the new one was read first
    assert store.kv_get(DETAIL_KEY.format(index=GOLDA_INDEX)).get("pay_date") == "2026-11-20"


def test_detail_outage_is_reported_in_the_run_notes_and_the_filings_are_kept(
    markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    store.kv_set(BACKFILL_MARKER, "2026-11-14")
    failing = DetailFetcher([_record(GOLDA_INDEX, "GOLDA", DIVIDEND_SUBJECT)], error=FetchError(KAP_DISCLOSURE_URL, 503, "down"))
    result = asyncio.run(KapDisclosuresCollector().run(_ctx(markets_settings, store, failing)))
    assert result.items == 1
    assert any("detail pages" in note and "may be missing" in note for note in result.notes)


def test_criteria_and_expected_posts_use_our_own_bot_profile_not_a_browser_identity(
    markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    http = DetailFetcher([_record(1696840, "TUCLK", "Finansal Rapor")], page="<html></html>")
    _run(markets_settings, store, http)
    assert http.post_profiles == ["bot"]


def test_corporate_action_step_failing_does_not_lose_the_filings(
    markets_settings: MarketsSettings, store: MarketsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(ctx: CollectorContext, filings: list[Any], **_: Any) -> list[Any]:
        raise RuntimeError("detail step broke")

    monkeypatch.setattr("awareness.markets.calendar.kap.corporate_action_events", boom)
    http = DetailFetcher([_record(GOLDA_INDEX, "GOLDA", DIVIDEND_SUBJECT)], page="<html></html>")
    assert _run(markets_settings, store, http) == 1
    assert len(store.query_corp(date(2026, 11, 1), date(2026, 12, 31), types=["filing"])) == 1


def test_no_detail_request_for_disclosures_without_a_corporate_action(
    markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    http = DetailFetcher([_record(1696840, "TUCLK", "Finansal Rapor")], page="<html></html>")
    assert _run(markets_settings, store, http) == 1
    assert http.gets == []


def test_corporate_action_events_direct_call_without_detail_match(
    markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    assert asyncio.run(corporate_action_events(_ctx(markets_settings, store, DetailFetcher([])), [])) == []


def test_stored_disclosures_never_read_are_swept_once(
    dividend_zero: str, markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    # A dividend disclosure stored before detail reading existed: the filing is there, its detail never read.
    (filing,) = parse_kap_disclosures([_record(GOLDA_INDEX, "GOLDA", DIVIDEND_SUBJECT)], fetched_at=NOW, url="u")
    store.upsert_corp_events([filing])
    http = DetailFetcher([], page=_paid(dividend_zero))  # today's listing is empty
    assert _run(markets_settings, store, http) == 1  # the dividend event from the swept detail page
    (event,) = store.query_corp(date(2026, 11, 1), date(2026, 12, 31), types=["dividend"], symbols=["GOLDA.IS"])
    assert event.date == date(2026, 11, 20) and event.sources[0].provider == "corp.kap_detail"
    assert http.gets == [KAP_DISCLOSURE_URL.format(index=GOLDA_INDEX)]
    _run(markets_settings, store, http)  # nothing left: the sweep rests for the day without a request
    assert len(http.gets) == 1 and store.kv_get(SWEEP_CLEAN_KEY) == "2026-11-14"
