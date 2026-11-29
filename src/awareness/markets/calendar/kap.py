"""KAP (Public Disclosure Platform, "Kamuyu Aydinlatma Platformu") disclosures of Borsa Istanbul companies.

``POST /tr/api/disclosure/members/byCriteria`` returns one JSON list of the disclosures published in a
window of Istanbul calendar dates. Each disclosure becomes one ``filing`` corporate event per listed
stock code, symbol ``{CODE}.IS`` (the showme BIST convention). Disclosures without a stock code (funds,
non-listed members) are skipped: there is no listed company to attach them to.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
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
SWEEP_CLEAN_KEY = "kap.detail_sweep_clean"  # Istanbul day on which no stored disclosure was left unread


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
        upserted, total = await self._fetch_window(ctx, today - timedelta(days=1), today)
        notes: list[str] = []
        days = self._missing_days(ctx.store.kv_get(BACKFILL_MARKER), today)
        if days:
            failed = 0
            for day in days:
                try:
                    count, report = await self._fetch_window(ctx, day, day)
                except Exception as exc:  # one bad day must not lose the rest of the backfill
                    failed += 1
                    log.warning("corp.kap: backfill of %s failed: %s", day, exc)
                    continue
                upserted += count
                total.add(report)
            notes.append(f"backfilled {len(days)} days ({failed} failed)")
        swept = await self._sweep_stored(ctx, today, total)
        if swept:
            upserted += swept[0]
            notes.append(f"read details of {swept[1]} stored dividend/capital disclosures")
        if total.missing:
            notes.append(
                f"{total.missing} KAP disclosures could not get their detail pages; "
                "dividend and split events for them may be missing"
            )
        if total.deferred:
            notes.append(f"{total.deferred} KAP detail pages deferred to a later run")
        ctx.store.kv_set(BACKFILL_MARKER, today.isoformat())
        return CollectorResult(items=upserted, notes=notes)

    @staticmethod
    async def _sweep_stored(ctx: CollectorContext, today: date, total: DetailReport) -> tuple[int, int] | None:
        """Read detail pages of STORED dividend/capital disclosures that were never read.

        Disclosures stored before detail reading existed (or while it failed) otherwise never get their dividend
        or bonus-issue event, because the regular path reads details only for the batch it just fetched. Runs
        every time while such disclosures exist (bounded by ``DETAIL_FETCH_LIMIT`` per run); once a sweep finds
        none, it rests until the next Istanbul day.
        """
        if total.deferred or ctx.store.kv_get(SWEEP_CLEAN_KEY) == today.isoformat():
            return None  # this run's own batch already used the detail budget, or nothing is left to read
        stored = ctx.store.query_corp(
            today - timedelta(days=BACKFILL_DAYS), today + timedelta(days=1), types=["filing"], limit=50_000
        )
        pending = [
            f for f in stored
            if isinstance(f.fields.get("kap_index"), int)
            and detail_kind(f.fields.get("subject")) is not None
            and ctx.store.kv_get(DETAIL_KEY.format(index=f.fields["kap_index"])) is None
        ]
        if not pending:
            ctx.store.kv_set(SWEEP_CLEAN_KEY, today.isoformat())
            return None
        report = DetailReport()
        try:
            events = await corporate_action_events(ctx, pending, report=report)
        except Exception as exc:  # the sweep is maintenance: it must never fail the disclosure run
            report.errors += 1
            total.add(report)
            log.warning("corp.kap: detail sweep of stored disclosures failed: %s", exc)
            return None
        total.add(report)
        read = len({f.fields["kap_index"] for f in pending}) - report.deferred
        return int(ctx.store.upsert_corp_events(events)) if events else 0, max(read, 0)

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
    async def _fetch_window(ctx: CollectorContext, start: date, end: date) -> tuple[int, DetailReport]:
        result = await ctx.http.post_json(
            KAP_CRITERIA_URL, json_body=criteria_body(start, end), profile="bot", headers=REQUEST_HEADERS
        )
        events = parse_kap_disclosures(result.json(), fetched_at=result.fetched_at, url=KAP_CRITERIA_URL)
        report = DetailReport()
        try:
            events = events + await corporate_action_events(ctx, events, report=report)
        except Exception as exc:  # the filings themselves must still be stored
            report.errors += 1
            log.warning("corp.kap: corporate actions from disclosure details failed: %s", exc)
        return int(ctx.store.upsert_corp_events(events)), report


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
            profile="bot",
            headers=REQUEST_HEADERS,
        )
        events, unmatched = parse_kap_expected(
            result.json(), title_codes=known_title_codes(ctx.store, today), fetched_at=result.fetched_at
        )
        upserted = ctx.store.upsert_corp_events(events)
        notes = [f"{unmatched} expected reports had no known stock code"] if unmatched else []
        return CollectorResult(items=upserted, notes=notes)


# ── dividends and bonus issues from the disclosure detail ─────────────────
#
# The list endpoint says only that a dividend or capital-increase disclosure exists. The amounts and
# dates are on its public page, https://www.kap.org.tr/tr/Bildirim/{index}, which the site renders
# server-side inside Next.js flight payloads (``self.__next_f.push``). That page is read once per
# disclosure with the shared fetcher, and the parsed values are cached in the store by disclosure index.

KAP_DETAIL_PROVIDER = "corp.kap_detail"
DETAIL_KEY = "kap.detail:{index}"
DETAIL_FETCH_LIMIT = 40  # detail pages read per run; the rest wait for a later run
DETAIL_RETRY = timedelta(hours=6)  # a page whose read failed is tried again after this; a settled page is not
_PUSH = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')
_KV_ROW = re.compile(r'class="bold font14">([^<]{1,300})</div></td><td><div[^>]*>([^<]{0,300})</div>')
_TAG = re.compile(r"<[^>]+>")
_ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
_CELL = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.S)
_DAY = re.compile(r"^(\d{2})[./](\d{2})[./](\d{4})$")


def _fold(text: object) -> str:
    """Lower case for Turkish text: dotted and dotless i are different letters."""
    return " ".join(str(text or "").replace("\u0130", "i").replace("I", "\u0131").lower().split())


def detail_kind(subject: object) -> str | None:
    """``dividend`` or ``capital`` when the disclosure's detail page can carry that action, else ``None``.

    Only the subject is read. Reports on the use of capital-increase proceeds are fund reports, not actions.
    """
    s = _fold(subject)
    if "kar pay\u0131 dağ\u0131t\u0131m" in s or "temettü" in s:
        return "dividend"
    if ("sermaye art\u0131r\u0131m\u0131" in s or "bedelsiz" in s) and "elde edilecek" not in s and "fon" not in s:
        return "capital"
    return None


def page_html(raw: str) -> str:
    """The detail page as HTML: the body is unpacked from the Next.js flight payload when the page has one."""
    if "__next_f.push" not in raw:
        return raw
    parts: list[str] = []
    for literal in _PUSH.findall(raw):
        try:
            parts.append(json.loads(literal))
        except ValueError:
            continue
    return "".join(parts)


def _strip_tags(html: str) -> str:
    return " ".join(_TAG.sub(" ", html).split())


def _number(raw: object) -> float | None:
    """A Turkish-formatted number (``1.234,5``, ``0,0000000``, ``% 0``); ``None`` when there is none."""
    s = str(raw or "").replace("%", "").replace(" ", "").strip()
    if not s or s in {"-", "--"}:
        return None
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _detail_day(raw: object) -> date | None:
    """``19.10.2026`` or ``19/10/2026``; ``None`` for anything else (including ``-``)."""
    match = _DAY.match(str(raw or "").strip())
    if match is None:
        return None
    try:
        return date(int(match[3]), int(match[2]), int(match[1]))
    except ValueError:
        return None


def _labels(html: str) -> dict[str, str]:
    """Folded label -> value for the two-column rows (``karar tarihi`` -> ``19.10.2026``)."""
    out: dict[str, str] = {}
    for label, value in _KV_ROW.findall(html):
        out.setdefault(_fold(label), value.strip())
    return out


def _label_value(labels: Mapping[str, str], needle: str) -> str | None:
    for label, value in labels.items():
        if needle in label:
            return value
    return None


def _taxonomy_value(html: str, *needles: str) -> str | None:
    """The value of the first capital-action row whose Turkish label holds a needle.

    Each row is laid out as Turkish label, English label, value, value. Returns the first value cell,
    which may not be a value at all (an empty row is followed by the next row's concept name).
    """
    tokens = [t.strip() for t in re.split(r"<[^>]+>", html) if t.strip()]
    for i, token in enumerate(tokens):
        folded = _fold(token)
        if any(needle in folded for needle in needles) and i + 2 < len(tokens):
            return tokens[i + 2]
    return None


def _share_groups(html: str) -> list[dict[str, Any]]:
    """Cash per 1 TL nominal share, one row per share group (``gross`` and ``net`` in TL).

    The dividend table lists the group, then gross TL, gross %, withholding %, net TL, net %; the
    payment-type column before them is not numeric and is skipped.
    """
    start = html.find("SHARE_DIVIDEND_FLEX_TABLE")
    if start < 0:
        return []
    end = html.find("</table>", start)
    groups: list[dict[str, Any]] = []
    for row in _ROW.findall(html[start: end if end > 0 else len(html)]):
        cells = [_strip_tags(cell) for cell in _CELL.findall(row)]
        if len(cells) < 2:
            continue
        numbers = [n for n in (_number(c) for c in cells[1:]) if n is not None]
        if len(numbers) < 5:
            continue
        groups.append({"group": cells[0], "gross": numbers[0], "net": numbers[-2]})
    return groups


def _iso(day: date | None) -> str | None:
    return day.isoformat() if day is not None else None


def parse_kap_detail(html: str, kind: str) -> dict[str, Any]:
    """The corporate action on a KAP detail page as plain values. A value that is not there is ``None``.

    The dividend's ex-date is not on these pages, so only the payment date is read for it.
    """
    if kind == "dividend":
        labels = _labels(html)
        groups = _share_groups(html)
        first = groups[0] if groups else {}
        return {
            "kind": kind,
            "meeting_date": _iso(_detail_day(_label_value(labels, "genel kurul tarihi"))),
            "pay_date": _iso(_detail_day(_label_value(labels, "ödeme tarihi"))),
            "ex_date": None,
            "gross_per_share": first.get("gross"),
            "net_per_share": first.get("net"),
            "groups": groups,
        }
    return {
        "kind": kind,
        "board_date": _iso(_detail_day(_taxonomy_value(html, "yönetim kurulu karar tarihi"))),
        "ex_date": _iso(
            _detail_day(_taxonomy_value(html, "bedelsiz pay alma hakk\u0131 kullan\u0131m başlang\u0131ç tarihi", "bonus issue ex-date"))
        ),
        "bonus_amount": _number(_taxonomy_value(html, "bedelsiz art\u0131r\u0131m tutar\u0131")),
        "capital_before": _number(_taxonomy_value(html, "mevcut sermaye")),
        "capital_after": _number(_taxonomy_value(html, "sonras\u0131 sermaye")),
    }


@dataclass
class DetailReport:
    """What one batch of disclosures could not get from its detail pages, for the collector notes.

    ``failed`` counts pages whose read failed (now, or still inside the retry window), ``errors`` counts
    a whole corporate-action step that raised, and ``deferred`` counts pages left for a later run by the budget.
    """

    failed: int = 0
    errors: int = 0
    deferred: int = 0

    @property
    def missing(self) -> int:
        return self.failed + self.errors

    def add(self, other: DetailReport) -> None:
        self.failed += other.failed
        self.errors += other.errors
        self.deferred += other.deferred


def _has_fields(detail: Mapping[str, Any]) -> bool:
    if detail.get("kind") == "dividend":
        return detail.get("pay_date") is not None or detail.get("gross_per_share") is not None
    return any(detail.get(k) is not None for k in ("bonus_amount", "ex_date", "capital_before"))


async def _read_detail(ctx: CollectorContext, url: str, index: int, kind: str, now: datetime) -> dict[str, Any]:
    """Fetch and parse one detail page, and cache the outcome.

    A read that fails is cached as ``failed`` until its retry time. A page that reads fine but has no
    corporate-action fields (a proposal, a zero-cash notice) is settled as ``no_action``: it is never read again.
    """
    try:
        result = await ctx.http.get(url, profile="bot", headers=REQUEST_HEADERS)
        detail = parse_kap_detail(page_html(result.text), kind)
    except Exception as exc:
        log.warning("corp.kap: detail %s could not be read: %s", index, exc)
        entry: dict[str, Any] = {"failed": str(exc)[:200], "retry_at": (now + DETAIL_RETRY).isoformat()}
    else:
        if _has_fields(detail):
            entry = {**detail, "read_at": now.isoformat()}
        else:
            entry = {"no_action": True, "read_at": now.isoformat()}
    ctx.store.kv_set(DETAIL_KEY.format(index=index), entry)
    return entry


async def corporate_action_events(
    ctx: CollectorContext, filings: list[CorpEvent], *, report: DetailReport | None = None
) -> list[CorpEvent]:
    """Dividend and bonus-issue events for this batch of disclosures, read from their detail pages.

    One detail page per disclosure, read at most ``DETAIL_FETCH_LIMIT`` times a run. Disclosures never
    read come before failed pages that are due for a retry, so a backlog of failures cannot starve new
    disclosures. An event needs a parsed date (a dividend's payment date, a bonus issue's start date);
    otherwise the filing alone is kept. A zero cash dividend is not an event. Shortfalls go to ``report``.
    """
    by_index: dict[int, list[CorpEvent]] = {}
    for filing in filings:
        index = filing.fields.get("kap_index")
        if isinstance(index, int) and detail_kind(filing.fields.get("subject")) is not None:
            by_index.setdefault(index, []).append(filing)
    now = ctx.now()
    stats = report if report is not None else DetailReport()
    out: list[CorpEvent] = []
    # (priority, index, group, kind): disclosures never read (priority 0) come before retries of failed reads (1)
    to_read: list[tuple[int, int, list[CorpEvent], str]] = []
    for index, group in by_index.items():
        kind = detail_kind(group[0].fields.get("subject"))
        if kind is None:
            continue
        entry = ctx.store.kv_get(DETAIL_KEY.format(index=index))
        if entry is None:
            to_read.append((0, index, group, kind))
        elif entry.get("failed"):
            if datetime.fromisoformat(entry["retry_at"]) > now:
                stats.failed += 1
            else:
                to_read.append((1, index, group, kind))
        else:
            out.extend(_group_events(group, entry, now))  # read before: settled, or a cached result
    to_read.sort(key=lambda item: item[0])  # stable: filing order within each priority
    reads = 0
    for _priority, index, group, kind in to_read:
        if reads >= DETAIL_FETCH_LIMIT:
            stats.deferred += 1
            continue
        reads += 1
        entry = await _read_detail(ctx, str(group[0].fields.get("url")), index, kind, now)
        if entry.get("failed"):
            stats.failed += 1
            continue
        out.extend(_group_events(group, entry, now))
    return out


def _group_events(group: list[CorpEvent], entry: Mapping[str, Any], now: datetime) -> list[CorpEvent]:
    out: list[CorpEvent] = []
    for filing in group:
        out.extend(_actions_for(filing, entry, now))
    return out


def _parse_iso(raw: object) -> date | None:
    try:
        return date.fromisoformat(str(raw)) if raw else None
    except ValueError:
        return None


def _actions_for(filing: CorpEvent, detail: Mapping[str, Any], fetched_at: datetime) -> list[CorpEvent]:
    url = str(filing.fields.get("url") or "")
    index = filing.fields.get("kap_index")
    provider = ProviderRef(provider=KAP_DETAIL_PROVIDER, url=url, fetched_at=fetched_at, basis="native")
    if detail.get("kind") == "dividend":
        gross = detail.get("gross_per_share")
        if gross == 0:
            return []  # no cash dividend this time
        ex_date = _parse_iso(detail.get("ex_date"))
        pay_date = _parse_iso(detail.get("pay_date"))
        day = ex_date or pay_date
        if day is None:
            return []  # no date on the page: the filing alone
        fields: dict[str, Any] = {
            "amount": gross,
            "net_amount": detail.get("net_per_share"),
            "currency": "TRY",
            "ex_date": _iso(ex_date),
            "pay_date": _iso(pay_date),
            "meeting_date": detail.get("meeting_date"),
            "groups": detail.get("groups") or [],
            "source_kind": "kap_dividend",
            "kap_index": index,
            "url": url,
            "country": "TR",
        }
        return [
            CorpEvent(
                id=stable_id("kap-dividend", index, filing.symbol, day.isoformat()),
                type="dividend",
                symbol=filing.symbol,
                company=filing.company,
                date=day,
                status="confirmed",
                fields=fields,
                sources=[provider],
            )
        ]
    bonus = detail.get("bonus_amount")
    ex_date = _parse_iso(detail.get("ex_date"))
    if not bonus or ex_date is None:
        return []  # a cash capital increase or decrease is not a split
    before = detail.get("capital_before")
    after = detail.get("capital_after")
    if before and after:
        factor: float | None = after / before
    elif before:
        factor = (before + bonus) / before
    else:
        factor = None
    fields = {
        "ratio": f"{factor:.6g}:1" if factor else None,
        "ratio_first": factor,
        "ratio_second": 1.0 if factor else None,
        "bonus_amount": bonus,
        "capital_before": before,
        "capital_after": after,
        "ex_date": ex_date.isoformat(),
        "source_kind": "kap_capital",
        "kap_index": index,
        "url": url,
        "country": "TR",
    }
    return [
        CorpEvent(
            id=stable_id("kap-split", index, filing.symbol, ex_date.isoformat()),
            type="split",
            symbol=filing.symbol,
            company=filing.company,
            date=ex_date,
            status="confirmed",
            fields=fields,
            sources=[provider],
        )
    ]
