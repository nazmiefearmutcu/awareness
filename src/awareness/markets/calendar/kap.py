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


class KapDisclosuresCollector:
    """KAP disclosures published yesterday and today (Istanbul dates), polled every 10 minutes."""

    name = "corp.kap"
    interval_s = 600
    lock_group: str | None = None

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        today = ctx.now().astimezone(ISTANBUL).date()
        body = criteria_body(today - timedelta(days=1), today)
        result = await ctx.http.post_json(
            KAP_CRITERIA_URL, json_body=body, profile="browser", headers=REQUEST_HEADERS
        )
        events = parse_kap_disclosures(result.json(), fetched_at=result.fetched_at, url=KAP_CRITERIA_URL)
        upserted = ctx.store.upsert_corp_events(events)
        return CollectorResult(items=upserted)
