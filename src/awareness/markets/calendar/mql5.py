"""MQL5 public economic calendar: server-rendered page parser and collector.

Source: ``https://www.mql5.com/en/economic-calendar`` (unofficial public page, owner-approved; honest
client only). The page lists about one week of events inside ``#economicCalendarTable``, one ``div`` per row::

    <div class="ec-table__item ec-table__item_inline">2026.11.22 21:45, NZD,
        <a href="/en/economic-calendar/new-zealand/retail-sales-qq">Retail Sales q/q</a>,
        Actual: 2.2%, Forecast: -0.2%, Previous: -0.4%</div>

Times are UTC. Rows without a link are holidays or observances and are skipped. The country comes from
the link's first path segment (EUR rows are FR/DE/IT/ES/EU), never from the currency. Unknown country slugs
are skipped and reported, never guessed.

Honesty rules: a value is never multiplied by its K/M/B/T suffix; missing values stay ``None``.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from lxml import etree
from lxml import html as lxml_html

from awareness.markets.calendar.econ_common import classify, display, event_id, parse_value, utc_of
from awareness.markets.calendar.economic import padded_bounds, store_merge
from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.http import FetchError
from awareness.markets.models import EconEvent, ProviderRef

log = logging.getLogger(__name__)

MQL5_URL = "https://www.mql5.com/en/economic-calendar"
PROVIDER = "mql5"

COUNTRY_SLUGS: dict[str, str] = {
    "united-states": "US",
    "euro-area": "EU",
    "european-union": "EU",
    "germany": "DE",
    "france": "FR",
    "italy": "IT",
    "spain": "ES",
    "netherlands": "NL",
    "belgium": "BE",
    "austria": "AT",
    "ireland": "IE",
    "portugal": "PT",
    "greece": "GR",
    "finland": "FI",
    "united-kingdom": "GB",
    "japan": "JP",
    "china": "CN",
    "hong-kong": "HK",
    "singapore": "SG",
    "south-korea": "KR",
    "india": "IN",
    "australia": "AU",
    "new-zealand": "NZ",
    "canada": "CA",
    "switzerland": "CH",
    "sweden": "SE",
    "norway": "NO",
    "denmark": "DK",
    "poland": "PL",
    "brazil": "BR",
    "mexico": "MX",
    "south-africa": "ZA",
    "turkey": "TR",
    "russia": "RU",
    "taiwan": "TW",
    "israel": "IL",
}

_TABLE_ITEM_XPATH = '//*[@id="economicCalendarTable"]//div[contains(concat(" ", normalize-space(@class), " "), " ec-table__item ")]'
_WHEN_FORMAT = "%Y.%m.%d %H:%M"
# "2026.11.22 21:45, NZD, " (text before the link) or "2026.11.23 00:00, JPY, Labour Thanksgiving Day" (holiday)
_LEAD_RE = re.compile(r"^\s*(\d{4}\.\d{2}\.\d{2} \d{2}:\d{2}),\s*([A-Za-z]{3}),\s*$")
_HOLIDAY_RE = re.compile(r"^\s*(\d{4}\.\d{2}\.\d{2} \d{2}:\d{2}),\s*([A-Za-z]{3}),\s*(.+?)\s*$", re.DOTALL)
# ", Actual: 2.2%, Forecast: -0.2%, Previous: -0.4%". Values may contain commas (1,234K), so a value runs
# until the next ", <Key>:" boundary or the end of the row.
_VALUE_RE = re.compile(
    r"(Actual|Forecast|Previous):\s*(.*?)\s*(?=,\s*(?:Actual|Forecast|Previous):|$)", re.DOTALL
)
_ZERO_WIDTH = "\u200b"
# Currency symbols parse_value understands; any other leading currency symbol (e.g. the Indian rupee sign)
# is dropped before parsing so the number and its K/M/B/T suffix still parse. The display string keeps it.
_PARSE_SYMBOLS = frozenset("$€£¥")
_COUNTRY_PREFIX_RE = re.compile(r"^[A-Za-z]{1,4}(?=[$€£¥])")


@dataclass(frozen=True)
class Mql5Row:
    when: datetime
    currency: str
    country: str
    title: str
    slug: str
    actual: str | None
    forecast: str | None
    previous: str | None


@dataclass
class _Scan:
    rows: list[Mql5Row]
    counters: dict[str, int]
    unknown_slugs: list[str]
    prefix_dropped: int = 0


def _numeric_text(shown: str) -> str:
    """Strip the country prefix and any currency sign ``parse_value`` does not know, keeping ``$€£¥``.

    ``HK$-19.300 B`` -> ``$-19.300 B``; ``₹ 1.5 %`` -> ``1.5 %``. The number and its K/M/B/T or % suffix are kept.
    """
    text = _COUNTRY_PREFIX_RE.sub("", shown.strip())
    if text and unicodedata.category(text[0]) == "Sc" and text[0] not in _PARSE_SYMBOLS:
        text = text[1:].strip()
    return text


def _shown(raw: str) -> str | None:
    """Stored display value: zero-width spaces removed (the page puts one after each currency sign), prefix and
    unknown currency sign dropped so every stored string parses back to the same number and unit on every merge.

    KNOWN ISSUE (misstated currency sign): the shared merge recomputes ``unit`` and the numeric values from these
    strings, and ``parse_value`` cannot read ``HK$-19.300 B``, so keeping the prefix would drop the value and unit
    on the next run. Dropping it makes ``HK$`` / ``S$`` / ``Mex$`` display as ``$``, which reads as US dollars.
    The record's ``currency`` field keeps the true code (HKD, SGD, MXN). Fixing this needs the shared merge
    (``econ_merge``) to read prefixed strings, which is outside this task; escalated to the owner.
    """
    return display(_numeric_text(display(raw.replace(_ZERO_WIDTH, "")) or "")) or None


def _prefix_dropped(raw: str) -> bool:
    """True when ``_shown`` drops a country prefix or an unknown currency sign from this raw value."""
    cleaned = display(raw.replace(_ZERO_WIDTH, "")) or ""
    return _numeric_text(cleaned) != cleaned


def _scan(html_text: str) -> _Scan:
    counters = {"holidays": 0, "unknown_country": 0, "malformed": 0}
    unknown: set[str] = set()
    rows: list[Mql5Row] = []
    prefix_dropped = 0
    if not html_text or not html_text.strip():
        return _Scan(rows, counters, [])
    try:
        doc = lxml_html.document_fromstring(html_text)
    except etree.ParserError:
        return _Scan(rows, counters, [])
    for item in doc.xpath(_TABLE_ITEM_XPATH):
        links = item.xpath("./a")
        if not links:
            match = _HOLIDAY_RE.match(item.text_content())
            if match:
                counters["holidays"] += 1
            else:
                counters["malformed"] += 1
            continue
        link = links[0]
        lead = _LEAD_RE.match(item.text or "")
        href = (link.get("href") or "").strip()
        parts = [p for p in href.split("/") if p]
        # expected: en / economic-calendar / <country-slug> / <event-slug>
        if lead is None or len(parts) < 3 or parts[1] != "economic-calendar":
            counters["malformed"] += 1
            continue
        slug = parts[2]
        title = display(link.text_content())
        if title is None:
            counters["malformed"] += 1
            continue
        tail = link.tail or ""
        found = _VALUE_RE.findall(tail)
        values = {key.lower(): _shown(val) for key, val in found}
        leftover = re.sub(r"[\s,]", "", _VALUE_RE.sub("", tail))
        if leftover:
            counters["malformed"] += 1
            continue
        try:
            when = datetime.strptime(lead.group(1), _WHEN_FORMAT).replace(tzinfo=UTC)
        except ValueError:
            counters["malformed"] += 1
            continue
        country = COUNTRY_SLUGS.get(slug)
        if country is None:
            counters["unknown_country"] += 1
            unknown.add(slug)
            continue
        if any(_prefix_dropped(val) for _, val in found):
            prefix_dropped += 1
        rows.append(
            Mql5Row(
                when=when,
                currency=lead.group(2).upper(),
                country=country,
                title=title,
                slug=slug,
                actual=values.get("actual"),
                forecast=values.get("forecast"),
                previous=values.get("previous"),
            )
        )
    return _Scan(rows, counters, sorted(unknown), prefix_dropped)


def parse_mql5_rows(html: str) -> tuple[list[Mql5Row], dict[str, int]]:
    """Parse the calendar page into event rows.

    Returns ``(rows, counters)``; ``counters`` holds ``holidays`` (link-less rows skipped), ``unknown_country``
    (slug not in ``COUNTRY_SLUGS``, skipped) and ``malformed`` (row skipped as unreadable).
    """
    scan = _scan(html)
    return scan.rows, scan.counters


def to_econ_events(rows: list[Mql5Row], *, fetched_at: datetime, url: str) -> list[EconEvent]:
    """Map parsed rows to ``EconEvent`` records with MQL5 provenance. Same-day repeats get time-of-day ids."""
    ref = ProviderRef(provider=PROVIDER, url=url, fetched_at=utc_of(fetched_at))
    out: dict[str, EconEvent] = {}
    # event_id keys on (country, title, UTC date). Two releases of one title on one day (two Lagarde speeches)
    # would collapse into one, so every member of such a group gets the time of day in its id instead.
    base_counts = Counter(event_id(r.country, r.title, utc_of(r.when)) for r in rows)
    for row in rows:
        when = utc_of(row.when)
        base_id = event_id(row.country, row.title, when)
        row_id = base_id if base_counts[base_id] == 1 else event_id(row.country, f"{row.title} {when:%H:%M}", when)
        table_importance, category = classify(row.title)
        actual_value, actual_unit = parse_value(_numeric_text(row.actual)) if row.actual else (None, None)
        forecast_value, forecast_unit = (
            parse_value(_numeric_text(row.forecast)) if row.forecast else (None, None)
        )
        previous_value, previous_unit = (
            parse_value(_numeric_text(row.previous)) if row.previous else (None, None)
        )
        no_values = row.actual is None and row.forecast is None and row.previous is None
        all_day = no_values and when.hour == 0 and when.minute == 0
        event = EconEvent(
            id=row_id,
            country=row.country,
            currency=row.currency,
            title=row.title,
            category=category,
            scheduled_at=when,
            all_day=all_day,
            importance=table_importance,
            actual=row.actual,
            forecast=row.forecast,
            previous=row.previous,
            actual_value=actual_value,
            forecast_value=forecast_value,
            previous_value=previous_value,
            unit=next((u for u in (actual_unit, forecast_unit, previous_unit) if u), None),
            sources=[ref],
        )
        out.setdefault(event.id, event)
    return list(out.values())


def _skipped_note(counters: dict[str, int], unknown_slugs: Iterable[str]) -> list[str]:
    notes: list[str] = []
    if counters["holidays"]:
        notes.append(f"{counters['holidays']} holiday row(s) skipped")
    if counters["malformed"]:
        notes.append(f"{counters['malformed']} malformed row(s) skipped")
    slugs = list(unknown_slugs)
    if slugs:
        notes.append(
            f"{counters['unknown_country']} row(s) skipped, unknown country slug(s): {', '.join(slugs)}"
        )
    return notes


class Mql5CalendarCollector:
    """MQL5 economic calendar (current week, as served by the public page)."""

    name = "econ.mql5"
    interval_s = 1800
    lock_group: str | None = "econ"

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        now = utc_of(ctx.now())
        response = await ctx.http.get(MQL5_URL, profile="bot")
        scan = _scan(response.text)
        if not scan.rows:
            raise FetchError(MQL5_URL, response.status, "no calendar rows parsed (layout changed?)")
        events = to_econ_events(scan.rows, fetched_at=response.fetched_at, url=MQL5_URL)
        notes = _skipped_note(scan.counters, scan.unknown_slugs)
        if scan.prefix_dropped:
            notes.append(
                f"{scan.prefix_dropped} row(s) stored without their currency prefix (HK$, S$, Mex$ etc. shown as $): "
                "values and units are right, the displayed sign is not; see the record currency field"
            )
        collapsed = len(scan.rows) - len(events)
        if collapsed:
            notes.append(
                f"{collapsed} same-day row(s) share an event id with an earlier row and were collapsed"
            )
        bounds = padded_bounds(events)
        if bounds is None:
            return CollectorResult(items=0, notes=notes)
        changed = store_merge(ctx, events, bounds[0], bounds[1], now)
        return CollectorResult(items=len(changed), notes=notes)


__all__ = [
    "COUNTRY_SLUGS",
    "MQL5_URL",
    "PROVIDER",
    "Mql5CalendarCollector",
    "Mql5Row",
    "parse_mql5_rows",
    "to_econ_events",
]
