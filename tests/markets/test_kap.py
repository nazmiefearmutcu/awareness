"""KAP disclosures: request shape, parsing (timezone, multi-code, skips, fields), collector and /filings."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from awareness.markets.api import MarketsAPI, create_markets_router
from awareness.markets.calendar.kap import (
    BACKFILL_DAYS,
    BACKFILL_MARKER,
    KAP_CRITERIA_URL,
    KAP_EXPECTED_URL,
    KapDisclosuresCollector,
    KapExpectedReportsCollector,
    criteria_body,
    expected_body,
    known_title_codes,
    parse_kap_disclosures,
    parse_kap_expected,
    title_key,
)
from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import Fetcher, FetchError, FetchResult
from awareness.markets.models import CorpEvent, stable_id
from awareness.markets.sources.registry import PublisherRegistry
from awareness.markets.store import MarketsStore

FETCHED = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)
NOW = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)  # 15:00 in Istanbul, 14 November
DISCLOSURE_URL = "https://www.kap.org.tr/tr/Bildirim/{}"


async def _no_sleep(_: float) -> None:
    return None


@pytest.fixture()
def kap_payload(fixture_bytes: Callable[[str], bytes]) -> bytes:
    return fixture_bytes("kap_by_criteria_handmade.json")


def _events(payload: bytes) -> list[CorpEvent]:
    return parse_kap_disclosures(json.loads(payload), fetched_at=FETCHED, url=KAP_CRITERIA_URL)


def _by(events: list[CorpEvent], symbol: str) -> CorpEvent:
    matches = [e for e in events if e.symbol == symbol]
    assert len(matches) == 1, symbol
    return matches[0]


# ── request ───────────────────────────────────────────────────────────────


def test_criteria_body_is_the_site_shape_for_a_window() -> None:
    body = criteria_body(date(2026, 11, 13), date(2026, 11, 14))
    assert body["fromDate"] == "2026-11-13" and body["toDate"] == "2026-11-14"
    assert body["memberType"] == "IGS" and body["disclosureClass"] == "" and body["fromSrc"] is False
    assert set(body) == {
        "fromDate", "toDate", "memberType", "mkkMemberOidList", "inactiveMkkMemberOidList", "disclosureClass",
        "subjectList", "isLate", "mainSector", "sector", "subSector", "marketOid", "index", "bdkReview",
        "bdkMemberOidList", "year", "term", "ruleType", "period", "fromSrc", "srcCategory", "disclosureIndexList",
    }


# ── parsing ───────────────────────────────────────────────────────────────


def test_publish_time_is_istanbul_local_converted_to_utc(kap_payload: bytes) -> None:
    merko = _by(_events(kap_payload), "MERKO.IS")
    assert merko.datetime_utc == datetime(2026, 11, 14, 20, 22, 34, tzinfo=UTC)  # 23:22:34 at UTC+3
    assert merko.fields["published_at"] == "2026-11-14T20:22:34+00:00"
    assert merko.date == date(2026, 11, 14)


def test_date_is_the_istanbul_day_even_when_utc_is_the_day_before(kap_payload: bytes) -> None:
    thy = _by(_events(kap_payload), "THYAO.IS")
    assert thy.datetime_utc == datetime(2026, 11, 13, 21, 30, 45, tzinfo=UTC)
    assert thy.date == date(2026, 11, 14)


def test_multi_code_disclosure_yields_one_event_per_code(kap_payload: bytes) -> None:
    events = _events(kap_payload)
    ekgyo = _by(events, "EKGYO.IS")
    isgyo = _by(events, "ISGYO.IS")
    assert ekgyo.fields["kap_index"] == isgyo.fields["kap_index"] == 1698300
    assert ekgyo.id == stable_id("kap", 1698300, "EKGYO")
    assert isgyo.id == stable_id("kap", 1698300, "ISGYO")
    assert ekgyo.id != isgyo.id
    assert ekgyo.datetime_utc == isgyo.datetime_utc


def test_disclosures_without_a_code_or_publish_time_are_skipped(kap_payload: bytes) -> None:
    events = _events(kap_payload)
    assert not any(e.fields["kap_index"] == 1698301 for e in events)  # fund, empty stockCodes
    assert not any(e.fields["kap_index"] == 1698303 for e in events)  # unparseable publishDate
    assert {e.symbol for e in events} == {"MERKO.IS", "EKGYO.IS", "ISGYO.IS", "THYAO.IS"}


def test_fields_url_provenance_and_material_flags(kap_payload: bytes) -> None:
    events = _events(kap_payload)
    merko = _by(events, "MERKO.IS")
    assert merko.type == "filing" and merko.status == "filed"
    assert merko.company == "MERKO GIDA SANAYİ VE TİCARET A.Ş."
    assert merko.fields["form"] == "ODA"
    assert merko.fields["category"] == "STT"
    assert merko.fields["subject"] == "Genel Kurul İşlemlerine İlişkin Bildirim"
    assert merko.fields["url"] == DISCLOSURE_URL.format(1698223)
    assert merko.fields["attachments"] == 5 and merko.fields["is_late"] is False
    assert merko.fields["country"] == "TR"
    assert merko.fields["material"] is True
    assert merko.sources[0].provider == "corp.kap"
    assert merko.sources[0].url == DISCLOSURE_URL.format(1698223)

    thy = _by(events, "THYAO.IS")
    assert thy.fields["form"] == "FR" and thy.fields["material"] is True
    assert thy.fields["is_late"] is True and thy.fields["attachments"] == 3


def test_summary_is_stripped_of_tabs_and_repeated_whitespace(kap_payload: bytes) -> None:
    ekgyo = _by(_events(kap_payload), "EKGYO.IS")
    assert ekgyo.fields["summary"] == "Pay geri alım programı hk. Kısa özet"


def test_non_material_class_is_not_flagged(fixture_bytes: Callable[[str], bytes]) -> None:
    payload = [
        {
            "publishDate": "14.11.2026 11:00:00", "kapTitle": "ABC A.Ş.", "disclosureClass": "DG",
            "summary": "x", "subject": "y", "stockCodes": "ABCDE", "disclosureIndex": 1, "isLate": False,
            "attachmentCount": None,
        }
    ]
    (event,) = parse_kap_disclosures(payload, fetched_at=FETCHED, url=KAP_CRITERIA_URL)
    assert event.fields["material"] is False
    assert event.fields["attachments"] is None  # unknown stays None, not 0


def test_non_list_payload_raises() -> None:
    with pytest.raises(ValueError):
        parse_kap_disclosures({"error": "nope"}, fetched_at=FETCHED, url=KAP_CRITERIA_URL)


# ── collector ─────────────────────────────────────────────────────────────


class FakeFetcher:
    """Stands in for ``Fetcher``: records the POST and returns a canned payload or raises."""

    def __init__(self, payload: bytes = b"[]", error: Exception | None = None) -> None:
        self.payload = payload
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def post_json(self, url: str, *, json_body: Any, profile: str = "bot", headers: Any = None, **_: Any) -> FetchResult:
        self.calls.append({"url": url, "json_body": json_body, "profile": profile, "headers": headers})
        if self.error is not None:
            raise self.error
        return FetchResult(url=url, status=200, content=self.payload, headers={}, fetched_at=FETCHED)


def _ctx(settings: MarketsSettings, store: MarketsStore, http: Any, now: datetime) -> CollectorContext:
    return CollectorContext(settings=settings, store=store, http=http, registry=PublisherRegistry([]), now=lambda: now)


def test_collector_asks_for_yesterday_to_today_in_istanbul_and_stores_events(
    markets_settings: MarketsSettings, store: MarketsStore, kap_payload: bytes
) -> None:
    store.kv_set(BACKFILL_MARKER, "2026-11-14")  # a run earlier today: nothing to backfill
    fake = FakeFetcher(kap_payload)
    result = asyncio.run(KapDisclosuresCollector().run(_ctx(markets_settings, store, fake, NOW)))
    assert result.items == 4  # MERKO, EKGYO + ISGYO, THYAO (fund and bad-time records skipped)
    (call,) = fake.calls
    assert call["url"] == KAP_CRITERIA_URL
    assert call["json_body"]["fromDate"] == "2026-11-13" and call["json_body"]["toDate"] == "2026-11-14"
    assert call["headers"] == {"Accept-Language": "tr"}
    stored = store.query_corp(date(2026, 11, 13), date(2026, 11, 14), types=["filing"], symbols=["THYAO.IS"])
    assert [e.fields["form"] for e in stored] == ["FR"]


def test_collector_window_follows_the_istanbul_date_not_utc(
    markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    late_utc = datetime(2026, 11, 14, 22, 30, tzinfo=UTC)  # already 15 November in Istanbul
    fake = FakeFetcher()
    asyncio.run(KapDisclosuresCollector().run(_ctx(markets_settings, store, fake, late_utc)))
    assert fake.calls[0]["json_body"]["fromDate"] == "2026-11-14"
    assert fake.calls[0]["json_body"]["toDate"] == "2026-11-15"


def test_collector_raises_on_fetch_failure(markets_settings: MarketsSettings, store: MarketsStore) -> None:
    fake = FakeFetcher(error=FetchError(KAP_CRITERIA_URL, 503, "unavailable"))
    with pytest.raises(FetchError):
        asyncio.run(KapDisclosuresCollector().run(_ctx(markets_settings, store, fake, NOW)))
    assert store.query_corp(date(2026, 11, 1), date(2026, 11, 30), types=["filing"]) == []


def test_collector_metadata() -> None:
    collector = KapDisclosuresCollector()
    assert collector.name == "corp.kap"
    assert collector.interval_s == 600


def test_real_fetcher_sends_a_json_post_with_turkish_language_and_no_email(
    markets_settings: MarketsSettings, store: MarketsStore, kap_payload: bytes
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=kap_payload, headers={"content-type": "application/json; charset=utf-8"})

    store.kv_set(BACKFILL_MARKER, "2026-11-14")  # a run earlier today: one request

    async def run() -> None:
        http = Fetcher(
            markets_settings, store, transport=httpx.MockTransport(handler),
            sleep=_no_sleep, host_intervals={"www.kap.org.tr": 0.0},
        )
        try:
            await KapDisclosuresCollector().run(_ctx(markets_settings, store, http, NOW))
        finally:
            await http.aclose()

    asyncio.run(run())
    (request,) = seen
    assert request.method == "POST"
    assert str(request.url) == KAP_CRITERIA_URL
    assert request.headers["accept-language"] == "tr"
    assert request.headers["content-type"].startswith("application/json")
    assert json.loads(request.content) == criteria_body(date(2026, 11, 13), date(2026, 11, 14))
    assert "@" not in request.headers["user-agent"]


# ── /v1/markets/filings ───────────────────────────────────────────────────


def _api_client(store: MarketsStore, settings: MarketsSettings) -> TestClient:
    api = MarketsAPI(
        settings=settings,
        get_store=lambda: store,
        get_registry=lambda: None,  # type: ignore[arg-type,return-value]
        get_fetcher=lambda: None,
        now=lambda: NOW,
    )
    app = FastAPI()
    app.include_router(create_markets_router(api))
    return TestClient(app)


@pytest.fixture()
def kap_store(store: MarketsStore, kap_payload: bytes) -> MarketsStore:
    store.upsert_corp_events(_events(kap_payload))
    return store


def test_filings_symbol_returns_kap_rows_with_kap_provider(
    markets_settings: MarketsSettings, kap_store: MarketsStore
) -> None:
    with _api_client(kap_store, markets_settings) as client:
        body = client.get("/v1/markets/filings", params={"symbols": "THYAO.IS"}).json()
    assert [r["symbol"] for r in body["data"]] == ["THYAO.IS"]
    assert body["data"][0]["sources"][0]["provider"] == "corp.kap"
    assert [p["provider"] for p in body["meta"]["providers"]] == ["corp.kap"]
    assert not any("SEC" in n for n in body["meta"]["notes"])


def test_filings_forms_filter_accepts_kap_classes(markets_settings: MarketsSettings, kap_store: MarketsStore) -> None:
    with _api_client(kap_store, markets_settings) as client:
        body = client.get("/v1/markets/filings", params={"forms": "ODA"}).json()
    assert {r["symbol"] for r in body["data"]} == {"MERKO.IS", "EKGYO.IS", "ISGYO.IS"}
    assert [p["provider"] for p in body["meta"]["providers"]] == ["corp.sec_filings", "corp.kap"]


def test_filings_material_only_keeps_fr_and_oda(markets_settings: MarketsSettings, kap_store: MarketsStore) -> None:
    with _api_client(kap_store, markets_settings) as client:
        body = client.get("/v1/markets/filings", params={"symbols": "MERKO.IS,THYAO.IS", "material_only": True}).json()
    assert {r["symbol"] for r in body["data"]} == {"MERKO.IS", "THYAO.IS"}


def test_filings_mixed_symbols_report_both_providers(markets_settings: MarketsSettings, kap_store: MarketsStore) -> None:
    with _api_client(kap_store, markets_settings) as client:
        body = client.get("/v1/markets/filings", params={"symbols": "THYAO.IS,AAPL"}).json()
    providers = [p["provider"] for p in body["meta"]["providers"]]
    assert providers == ["corp.sec_filings", "corp.sec_submissions", "corp.kap"]
    assert [r["symbol"] for r in body["data"]] == ["THYAO.IS"]


# ── backfill ──────────────────────────────────────────────────────────────


def test_first_run_backfills_one_day_per_request_then_never_again(
    markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    fake = FakeFetcher()
    result = asyncio.run(KapDisclosuresCollector().run(_ctx(markets_settings, store, fake, NOW)))
    assert len(fake.calls) == BACKFILL_DAYS  # today+yesterday, then days 2..30 one at a time
    backfill = [c["json_body"] for c in fake.calls[1:]]
    assert all(b["fromDate"] == b["toDate"] for b in backfill)
    assert backfill[0]["fromDate"] == "2026-11-12" and backfill[-1]["fromDate"] == "2026-10-15"
    assert store.kv_get(BACKFILL_MARKER) == "2026-11-14"
    assert result.notes == [f"backfilled {BACKFILL_DAYS - 1} days (0 failed)"]
    fake.calls.clear()
    asyncio.run(KapDisclosuresCollector().run(_ctx(markets_settings, store, fake, NOW)))
    assert len(fake.calls) == 1


class FlakyFetcher(FakeFetcher):
    """Fails one backfill day; every other request answers the canned payload."""

    async def post_json(self, url: str, *, json_body: Any, **kw: Any) -> FetchResult:
        if json_body.get("fromDate") == "2026-11-10" and json_body.get("toDate") == "2026-11-10":
            self.calls.append({"url": url, "json_body": json_body})
            raise FetchError(url, 503, "unavailable")
        return await super().post_json(url, json_body=json_body, **kw)


def test_a_failed_backfill_day_is_skipped_and_reported(markets_settings: MarketsSettings, store: MarketsStore) -> None:
    fake = FlakyFetcher()
    result = asyncio.run(KapDisclosuresCollector().run(_ctx(markets_settings, store, fake, NOW)))
    assert result.notes == [f"backfilled {BACKFILL_DAYS - 1} days (1 failed)"]
    assert store.kv_get(BACKFILL_MARKER) == "2026-11-14"


# ── expected financial reports ───────────────────────────────────────────

EXPECTED = [
    {"kapTitle": "AKTİF YATIRIM BANKASI A.Ş.", "ruleTypeTerm": "9 Aylık", "startDate": "01.10.2026",
     "endDate": "19.11.2026", "stockCode": "AFB, AKTIF", "subject": "Finansal Rapor", "year": 2026},
    {"kapTitle": "TÜRK HAVA YOLLARI A.O.", "ruleTypeTerm": "9 Aylık", "startDate": "01.10.2026",
     "endDate": "24.11.2026", "stockCode": None, "subject": "Finansal Rapor", "year": 2026},
    {"kapTitle": "BİLİNMEYEN A.Ş.", "ruleTypeTerm": "9 Aylık", "startDate": "01.10.2026",
     "endDate": "30.11.2026", "stockCode": None, "subject": "Finansal Rapor", "year": 2026},
    {"kapTitle": "ATLAS MENKUL KIYMETLER YATIRIM ORTAKLIĞI A.Ş.", "ruleTypeTerm": "45. Hafta",
     "startDate": "11.11.2026", "endDate": "16.11.2026", "stockCode": "ATLAS", "subject": "Haftalık Rapor", "year": 2026},
]


def test_expected_body_is_the_site_shape() -> None:
    body = expected_body(date(2026, 11, 14), date(2026, 12, 31))
    assert body["startDate"] == "2026-11-14" and body["endDate"] == "2026-12-31"
    assert body["memberTypes"] == ["IGS"] and body["subjects"] == []


def test_expected_reports_become_estimated_earnings_on_the_deadline() -> None:
    events, unmatched = parse_kap_expected(
        EXPECTED, title_codes={title_key("TÜRK HAVA YOLLARI A.O."): ["THYAO"]}, fetched_at=FETCHED
    )
    by = {e.symbol: e for e in events}
    assert set(by) == {"AFB.IS", "AKTIF.IS", "THYAO.IS"}  # weekly fund report skipped, unknown title skipped
    assert unmatched == 1
    thy = by["THYAO.IS"]
    assert thy.type == "earnings" and thy.status == "estimated" and thy.date == date(2026, 11, 24)
    assert thy.fields["source_kind"] == "kap_expected_report" and thy.fields["period"] == "9 Aylık"
    assert thy.fields["deadline"] == "2026-11-24" and thy.fields["window_start"] == "2026-10-01"
    assert thy.sources[0].provider == "corp.kap_expected"


def test_known_title_codes_are_learned_from_stored_disclosures(store: MarketsStore, kap_payload: bytes) -> None:
    store.upsert_corp_events(_events(kap_payload))
    codes = known_title_codes(store, date(2026, 11, 14))
    assert any("THYAO" in v for v in codes.values())
    assert all(not code.endswith(".IS") for v in codes.values() for code in v)


def test_expected_collector_posts_a_60_day_window_and_stores_events(
    markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    fake = FakeFetcher(json.dumps(EXPECTED).encode("utf-8"))
    result = asyncio.run(KapExpectedReportsCollector().run(_ctx(markets_settings, store, fake, NOW)))
    (call,) = fake.calls
    assert call["url"] == KAP_EXPECTED_URL
    assert call["json_body"]["startDate"] == "2026-11-14" and call["json_body"]["endDate"] == "2027-01-13"
    assert result.items == 2  # AFB + AKTIF; THYAO and the unknown title have no stored code here
    assert result.notes == ["2 expected reports had no known stock code"]
    stored = store.query_corp(date(2026, 11, 1), date(2026, 12, 31), types=["earnings"], symbols=["AKTIF.IS"])
    assert [e.status for e in stored] == ["estimated"]


def test_a_service_outage_is_caught_up_from_the_last_run_day(markets_settings: MarketsSettings, store: MarketsStore) -> None:
    store.kv_set(BACKFILL_MARKER, "2026-11-01")  # last run 13 days ago: the service was down since
    fake = FakeFetcher()
    result = asyncio.run(KapDisclosuresCollector().run(_ctx(markets_settings, store, fake, NOW)))
    backfill = [c["json_body"]["fromDate"] for c in fake.calls[1:]]
    assert backfill[0] == "2026-11-12" and backfill[-1] == "2026-11-01"  # the partial last-run day is refetched
    assert len(backfill) == 12
    assert result.notes == ["backfilled 12 days (0 failed)"]
    assert store.kv_get(BACKFILL_MARKER) == "2026-11-14"


def test_a_marker_older_than_the_window_is_capped_at_the_backfill_window(
    markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    store.kv_set(BACKFILL_MARKER, "2026-01-01")
    fake = FakeFetcher()
    asyncio.run(KapDisclosuresCollector().run(_ctx(markets_settings, store, fake, NOW)))
    assert len(fake.calls) == BACKFILL_DAYS  # window + 29 days, never months of requests
