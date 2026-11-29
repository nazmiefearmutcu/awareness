"""Official US release schedule from the FRED release calendar (keyless, robots-allowed).

The weekly aggregators (MQL5, ForexFactory) only carry the current week, and the BLS schedule refuses this client.
FRED's public release calendar (https://fred.stlouisfed.org/releases/calendar, "All times are US Central Time")
lists every scheduled release with its time; this collector maps the market-moving ones to the calendar titles the
other providers use (so later MQL5 rows with forecasts and actuals merge into the same events) and stores them as
schedule-only rows (provider ``fredcal``). Nothing is invented: a release that is not listed is not created.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from html import unescape
from typing import Any
from zoneinfo import ZoneInfo

from lxml import html as lxml_html

from awareness.markets.calendar.econ_common import classify, event_id
from awareness.markets.calendar.economic import day_bounds, store_merge
from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.http import FetchError
from awareness.markets.models import EconEvent, ProviderRef

FRED_CALENDAR_URL = "https://fred.stlouisfed.org/releases/calendar"
PROVIDER = "fredcal"
CENTRAL = ZoneInfo("America/Chicago")
DAYS_AHEAD = 28
MAX_PAGES = 25

# FRED release name -> calendar events it publishes (title as MQL5/ForexFactory name it, importance).
RELEASES: dict[str, list[tuple[str, int]]] = {
    "Employment Situation": [("Nonfarm Payrolls", 3), ("Unemployment Rate", 3), ("Average Hourly Earnings m/m", 2)],
    "Consumer Price Index": [("CPI m/m", 3), ("Core CPI m/m", 3), ("CPI y/y", 3), ("Core CPI y/y", 3)],
    "Producer Price Index": [("PPI m/m", 2)],
    "Advance Monthly Sales for Retail and Food Services": [("Retail Sales m/m", 3)],
    "Gross Domestic Product": [("GDP q/q", 3)],
    "Personal Income and Outlays": [("Core PCE Price Index m/m", 3), ("Personal Spending m/m", 2)],
    "Job Openings and Labor Turnover Survey": [("JOLTS Job Openings", 2)],
    "Unemployment Insurance Weekly Claims Report": [("Initial Jobless Claims", 2)],
    "G.17 Industrial Production and Capacity Utilization": [("Industrial Production m/m", 2)],
    "New Residential Construction": [("Housing Starts", 2), ("Building Permits", 2)],
    "ADP National Employment Report": [("ADP Nonfarm Employment Change", 2)],
    "University of Michigan: Consumer Sentiment": [("Michigan Consumer Sentiment", 2)],
    "Durable Goods": [("Durable Goods Orders m/m", 2)],
    "Advance Durable Goods Manufacturers' Shipments, Inventories and Orders": [("Durable Goods Orders m/m", 2)],
}
_DAY_RE = re.compile(
    r"^(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\s+([A-Za-z]+)\s+(\d{1,2}),\s+(\d{4})$"
)
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})\s*(am|pm)$", re.IGNORECASE)
_MONTHS = {m: i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November",
     "December"], start=1)}


def _clean(text: str | None) -> str:
    return re.sub(r"\s+", " ", unescape(text or "")).strip()


def parse_fred_calendar(page: str) -> tuple[list[tuple[datetime, str]], bool]:
    """Rows of one calendar page as ``(UTC release time, release name)`` plus whether a next page exists.

    Day header rows set the date; a blank time cell repeats the previous time; "N/A" (no time published) rows are
    skipped because a release without a time is not a schedulable event.
    """
    doc = lxml_html.fromstring(page)
    rows: list[tuple[datetime, str]] = []
    day: date | None = None
    last_time: time | None = None
    for tr in doc.iter("tr"):
        cells = tr.findall("td")
        if len(cells) == 1:
            match = _DAY_RE.match(_clean(cells[0].text_content()))
            if match:
                day = date(int(match.group(4)), _MONTHS.get(match.group(2), 0) or 1, int(match.group(3)))
                last_time = None
            continue
        if len(cells) != 2 or day is None:
            continue
        stamp = _clean(cells[0].text_content())
        link = cells[1].find(".//a")
        name = _clean(link.text_content() if link is not None else cells[1].text_content())
        if stamp:
            tm = _TIME_RE.match(stamp)
            last_time = None
            if tm:
                hour = int(tm.group(1)) % 12 + (12 if tm.group(3).lower() == "pm" else 0)
                last_time = time(hour, int(tm.group(2)))
        if last_time is None or not name:
            continue
        local = datetime.combine(day, last_time, CENTRAL)
        rows.append((local.astimezone(ZoneInfo("UTC")), name))
    has_next = ("pageID=" in page and "Next &raquo;" in page) or "Next »" in page
    return rows, has_next


def to_events(rows: list[tuple[datetime, str]], *, fetched_at: datetime, url: str) -> list[EconEvent]:
    ref = ProviderRef(provider=PROVIDER, url=url, fetched_at=fetched_at, basis="native")
    out: dict[str, EconEvent] = {}
    for when, name in rows:
        for title, importance in RELEASES.get(name, []):
            rule_importance, category = classify(title)
            event = EconEvent(
                id=event_id("US", title, when),
                country="US",
                currency="USD",
                title=title,
                category=category,
                scheduled_at=when,
                importance=max(importance, rule_importance),
                description=f"FRED release: {name}",
                sources=[ref],
            )
            out.setdefault(event.id, event)
    return list(out.values())


class FredReleaseCalendarCollector:
    """US release schedule (next four weeks) from FRED's public release calendar."""

    name = "econ.fred_calendar"
    interval_s = 12 * 3600
    lock_group: str | None = "econ"

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        now = ctx.now()
        today = now.date()
        end = today + timedelta(days=DAYS_AHEAD)
        params: dict[str, Any] = {"vs": today.isoformat(), "ve": end.isoformat()}
        rows: list[tuple[datetime, str]] = []
        pages = 0
        fetched_at = now
        for page_id in range(1, MAX_PAGES + 1):
            query = dict(params, pageID=page_id) if page_id > 1 else params
            try:
                result = await ctx.http.get(FRED_CALENDAR_URL, profile="bot", params=query)
            except FetchError:
                if page_id == 1:
                    raise
                break
            fetched_at = result.fetched_at
            page_rows, has_next = parse_fred_calendar(result.text)
            rows.extend(page_rows)
            pages += 1
            if not has_next or not page_rows:
                break
        events = to_events(rows, fetched_at=fetched_at, url=FRED_CALENDAR_URL)
        if not events:
            return CollectorResult(items=0, notes=[f"{pages} page(s), {len(rows)} release row(s), none mapped"])
        start, stop = day_bounds(today, end)
        changed = store_merge(ctx, events, start, stop, now)
        return CollectorResult(items=len(changed), notes=[f"{pages} page(s), {len(events)} mapped event(s)"])


__all__ = ["FRED_CALENDAR_URL", "RELEASES", "FredReleaseCalendarCollector", "parse_fred_calendar", "to_events"]
