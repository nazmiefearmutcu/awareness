"""KAP (Public Disclosure Platform, "Kamuyu Aydinlatma Platformu") disclosures of Borsa Istanbul companies.

``POST /tr/api/disclosure/members/byCriteria`` returns one JSON list of the disclosures published in a
window of Istanbul calendar dates. Each disclosure becomes one ``filing`` corporate event per listed
stock code, symbol ``{CODE}.IS`` (the showme BIST convention). Disclosures without a stock code (funds,
non-listed members) are skipped: there is no listed company to attach them to.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.models import CorpEvent, ProviderRef, stable_id

log = logging.getLogger(__name__)

KAP_PROVIDER = "corp.kap"
KAP_SYMBOL_SUFFIX = ".IS"  # showme BIST symbol convention: THYAO.IS
KAP_CRITERIA_URL = "https://www.kap.org.tr/tr/api/disclosure/members/byCriteria"
KAP_DISCLOSURE_URL = "https://www.kap.org.tr/tr/Bildirim/{index}"
# Turkey has used UTC+3 without daylight saving since 2016, so a fixed offset is exact.
ISTANBUL = timezone(timedelta(hours=3), "Europe/Istanbul")
PUBLISH_FORMAT = "%d.%m.%Y %H:%M:%S"
REQUEST_HEADERS: Mapping[str, str] = {"Accept-Language": "tr"}
# Classes whose disclosures are market-moving: material event (ODA) and financial report (FR).
MATERIAL_CLASSES: frozenset[str] = frozenset({"ODA", "FR"})


def criteria_body(from_day: date, to_day: date) -> dict[str, Any]:
    """The body the site sends for "every member, every class" over an Istanbul date window."""
    return {
        "fromDate": from_day.isoformat(),
        "toDate": to_day.isoformat(),
        "memberType": "IGS",
        "mkkMemberOidList": [],
        "inactiveMkkMemberOidList": [],
        "disclosureClass": "",
        "subjectList": [],
        "isLate": "",
        "mainSector": "",
        "sector": "",
        "subSector": "",
        "marketOid": "",
        "index": "",
        "bdkReview": "",
        "bdkMemberOidList": [],
        "year": "",
        "term": "",
        "ruleType": "",
        "period": "",
        "fromSrc": False,
        "srcCategory": "",
        "disclosureIndexList": [],
    }


def _text(value: object) -> str:
    """Collapse tabs, newlines and repeated spaces; ``None`` becomes ``""``."""
    if value is None:
        return ""
    return " ".join(str(value).split())


def _publish_utc(raw: object) -> datetime | None:
    """``publishDate`` (``14.11.2026 23:22:34``, Istanbul local) as an aware UTC datetime."""
    if not isinstance(raw, str):
        return None
    try:
        local = datetime.strptime(raw.strip(), PUBLISH_FORMAT)
    except ValueError:
        return None
    return local.replace(tzinfo=ISTANBUL).astimezone(UTC)


def _codes(raw: object) -> list[str]:
    """``stockCodes`` (``"EKGYO, ISGYO"``) as unique upper-case codes in order."""
    if not isinstance(raw, str):
        return []
    out: list[str] = []
    for part in raw.split(","):
        code = part.strip().upper()
        if code and code not in out:
            out.append(code)
    return out


def _disclosure_index(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


def parse_kap_disclosures(payload: object, *, fetched_at: datetime, url: str) -> list[CorpEvent]:
    """KAP ``byCriteria`` disclosures as ``filing`` corporate events, one per listed stock code.

    ``date`` is the Istanbul publish date; ``datetime_utc`` is the exact publish instant. A record
    without a usable index, stock code or publish time is skipped. Raises ``ValueError`` when the
    payload is not a list.
    """
    if not isinstance(payload, list):
        raise ValueError("unexpected KAP byCriteria layout")
    events: list[CorpEvent] = []
    seen: set[str] = set()
    for record in payload:
        if not isinstance(record, dict):
            continue
        index = _disclosure_index(record.get("disclosureIndex"))
        codes = _codes(record.get("stockCodes"))
        if index is None or not codes:
            continue
        published = _publish_utc(record.get("publishDate"))
        if published is None:
            log.warning("corp.kap: unparseable publishDate on disclosure %s", index)
            continue
        disclosure_url = KAP_DISCLOSURE_URL.format(index=index)
        disclosure_class = _text(record.get("disclosureClass")).upper()
        company = _text(record.get("kapTitle"))
        attachments = record.get("attachmentCount")
        fields: dict[str, Any] = {
            "form": disclosure_class,
            "subject": _text(record.get("subject")),
            "summary": _text(record.get("summary")),
            "category": _text(record.get("disclosureCategory")),
            "kap_index": index,
            "url": disclosure_url,
            "company": company,
            "published_at": published.isoformat(),
            "is_late": record.get("isLate") is True,
            "attachments": attachments if isinstance(attachments, int) and not isinstance(attachments, bool) else None,
            "material": disclosure_class in MATERIAL_CLASSES,
            "country": "TR",
        }
        local_day = published.astimezone(ISTANBUL).date()
        provider = ProviderRef(provider=KAP_PROVIDER, url=disclosure_url, fetched_at=fetched_at, basis="native")
        for code in codes:
            event_id = stable_id("kap", index, code)
            if event_id in seen:
                continue
            seen.add(event_id)
            events.append(
                CorpEvent(
                    id=event_id,
                    type="filing",
                    symbol=f"{code}{KAP_SYMBOL_SUFFIX}",
                    company=company or code,
                    date=local_day,
                    datetime_utc=published,
                    status="filed",
                    fields=dict(fields),
                    sources=[provider],
                )
            )
    return events


BACKFILL_DAYS = 30  # one request per day: a query window is capped at 2000 records
BACKFILL_MARKER = "kap.backfilled"


class KapDisclosuresCollector:
    """KAP disclosures published yesterday and today (Istanbul dates), polled every 10 minutes.

    The first run also backfills the previous ``BACKFILL_DAYS`` days, one day per request (the
    endpoint returns at most 2000 records per query, about ten days' worth), so a BIST symbol has
    a month of disclosures from the start. A day that fails is skipped and reported, not retried.
    """

    name = "corp.kap"
    interval_s = 600
    lock_group: str | None = None

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        today = ctx.now().astimezone(ISTANBUL).date()
        upserted = await self._fetch_window(ctx, today - timedelta(days=1), today)
        notes: list[str] = []
        days = self._missing_days(ctx.store.kv_get(BACKFILL_MARKER), today)
        if days:
            failed = 0
            for day in days:
                try:
                    upserted += await self._fetch_window(ctx, day, day)
                except Exception as exc:  # one bad day must not lose the rest of the backfill
                    failed += 1
                    log.warning("corp.kap: backfill of %s failed: %s", day, exc)
            notes.append(f"backfilled {len(days)} days ({failed} failed)")
        ctx.store.kv_set(BACKFILL_MARKER, today.isoformat())
        return CollectorResult(items=upserted, notes=notes)

    @staticmethod
    def _missing_days(marker: object, today: date) -> list[date]:
        """Days older than yesterday that no run has covered, newest first, at most ``BACKFILL_DAYS`` back.

        The marker is the Istanbul day of the last run, which fetched that day only up to the run time,
        so it is refetched. No marker (first run) means the whole backfill window. A service that was
        down for two weeks therefore catches up on those two weeks instead of leaving a hole.
        """
        oldest = today - timedelta(days=BACKFILL_DAYS)
        start = oldest
        if marker:
            try:
                start = max(oldest, date.fromisoformat(str(marker)))
            except ValueError:
                start = oldest
        last = today - timedelta(days=2)
        if start > last:
            return []
        return [last - timedelta(days=i) for i in range((last - start).days + 1)]

    @staticmethod
    async def _fetch_window(ctx: CollectorContext, start: date, end: date) -> int:
        result = await ctx.http.post_json(
            KAP_CRITERIA_URL, json_body=criteria_body(start, end), profile="browser", headers=REQUEST_HEADERS
        )
        events = parse_kap_disclosures(result.json(), fetched_at=result.fetched_at, url=KAP_CRITERIA_URL)
        return int(ctx.store.upsert_corp_events(events))


# ── expected financial reports ─────────────────────────────────────────────

KAP_EXPECTED_URL = "https://www.kap.org.tr/tr/api/expected-disclosure-inquiry/company"
KAP_EXPECTED_PAGE = "https://www.kap.org.tr/tr/beklenen-bildirim-sorgu"
KAP_EXPECTED_PROVIDER = "corp.kap_expected"
EXPECTED_SUBJECT = "Finansal Rapor"  # weekly fund reports and declarations are not earnings events
EXPECTED_HORIZON_DAYS = 60
DATE_FORMAT = "%d.%m.%Y"


def expected_body(start: date, end: date) -> dict[str, Any]:
    """The body the expected-disclosure page sends for every listed company over a date window."""
    return {
        "startDate": start.isoformat(),
        "endDate": end.isoformat(),
        "memberTypes": ["IGS"],
        "mkkMemberOidList": [],
        "disclosureClass": "",
        "subjects": [],
        "mainSector": "",
        "sector": "",
        "subSector": "",
        "market": "",
        "index": "",
        "year": "",
        "term": "",
        "ruleType": "",
    }


def title_key(title: object) -> str:
    """Company title folded for matching (KAP uses the same upper-case Turkish title in both APIs)."""
    return " ".join(str(title or "").split()).casefold()


def known_title_codes(store: Any, today: date, *, days: int = 120) -> dict[str, list[str]]:
    """Company title -> stock codes, learned from stored KAP disclosures (they carry both)."""
    out: dict[str, list[str]] = {}
    for event in store.query_corp(today - timedelta(days=days), today + timedelta(days=1), types=["filing"]):
        if not event.sources or event.sources[0].provider != KAP_PROVIDER or not event.symbol:
            continue
        code = event.symbol.removesuffix(KAP_SYMBOL_SUFFIX)
        codes = out.setdefault(title_key(event.fields.get("company") or event.company), [])
        if code not in codes:
            codes.append(code)
    return out


def _day(raw: object) -> date | None:
    try:
        return datetime.strptime(str(raw).strip(), DATE_FORMAT).date()
    except ValueError:
        return None


def parse_kap_expected(
    payload: object, *, title_codes: Mapping[str, list[str]], fetched_at: datetime
) -> tuple[list[CorpEvent], int]:
    """Expected financial reports as ``earnings`` events dated on the filing deadline.

    One event per stock code (from ``stockCode``, else matched by company title against stored
    disclosures). The status is ``estimated``: KAP gives the legal deadline window, not the day the
    company will publish. Returns ``(events, unmatched)``: reports whose company has no known code.
    Raises ``ValueError`` when the payload is not a list.
    """
    if not isinstance(payload, list):
        raise ValueError("unexpected KAP expected-disclosure layout")
    events: list[CorpEvent] = []
    unmatched = 0
    for record in payload:
        if not isinstance(record, dict) or _text(record.get("subject")) != EXPECTED_SUBJECT:
            continue
        deadline = _day(record.get("endDate"))
        if deadline is None:
            continue
        company = _text(record.get("kapTitle"))
        codes = _codes(record.get("stockCode")) or list(title_codes.get(title_key(company), []))
        if not codes:
            unmatched += 1
            continue
        window_start = _day(record.get("startDate"))
        period = _text(record.get("ruleTypeTerm"))
        year = record.get("year")
        fields: dict[str, Any] = {
            "source_kind": "kap_expected_report",
            "report": EXPECTED_SUBJECT,
            "period": period,
            "year": year if isinstance(year, int) else None,
            "window_start": window_start.isoformat() if window_start else None,
            "deadline": deadline.isoformat(),
            "url": KAP_EXPECTED_PAGE,
            "country": "TR",
        }
        provider = ProviderRef(provider=KAP_EXPECTED_PROVIDER, url=KAP_EXPECTED_PAGE, fetched_at=fetched_at, basis="native")
        for code in codes:
            events.append(
                CorpEvent(
                    id=stable_id("kap-expected", code, period, year, deadline.isoformat()),
                    type="earnings",
                    symbol=f"{code}{KAP_SYMBOL_SUFFIX}",
                    company=company or code,
                    exchange="XIST",
                    date=deadline,
                    status="estimated",
                    fields=dict(fields),
                    sources=[provider],
                )
            )
    return events, unmatched


class KapExpectedReportsCollector:
    """KAP's expected financial reports for the next ``EXPECTED_HORIZON_DAYS`` days, every 6 hours."""

    name = KAP_EXPECTED_PROVIDER
    interval_s = 6 * 3600
    lock_group: str | None = None

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        today = ctx.now().astimezone(ISTANBUL).date()
        result = await ctx.http.post_json(
            KAP_EXPECTED_URL,
            json_body=expected_body(today, today + timedelta(days=EXPECTED_HORIZON_DAYS)),
            profile="browser",
            headers=REQUEST_HEADERS,
        )
        events, unmatched = parse_kap_expected(
            result.json(), title_codes=known_title_codes(ctx.store, today), fetched_at=result.fetched_at
        )
        upserted = ctx.store.upsert_corp_events(events)
        notes = [f"{unmatched} expected reports had no known stock code"] if unmatched else []
        return CollectorResult(items=upserted, notes=notes)
