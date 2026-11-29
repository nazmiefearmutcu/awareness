"""Zacks earnings calendar: every US earnings report per business day, with time and EPS.

Source (honest client, UA only; robots.txt has no ``Disallow`` for ``/includes/`` under ``User-agent: *``)::

    GET https://www.zacks.com/includes/classes/z2_class_calendarfunctions_data.php
        ?calltype=eventscal&date=<unix ts of the day 12:00 UTC>&type=1&pagesize=500&_=<same ts>

Zacks reads the timestamp in US Central time: 00:00 UTC is 18:00 of the PREVIOUS day there and returns that day's
list (verified 2026-11-29: the 00:00 UTC stamp of 2026-12-03 returned CRM/SNOW, the Wednesday reporters, while
12:00 UTC returned DG/KR/DOCU, the Thursday ones). Noon UTC is 06:00 Central on the same day.

The response is JavaScript: ``window.app_data = { "data" : [ [cell, ...], ... ] };``.

Verified cell mapping (fixtures ``tests/markets/fixtures/v2/zacks``: 2026-11-25 and 2026-11-20 are past days, 2026-12-02 is
an upcoming day):

* 10-cell rows (days with a report table):
    0 symbol (``rel="..."``), 1 company (``title`` attribute), 2 market cap in $M, 3 time (``bmo`` / ``amc`` / ``--``),
    4 EPS estimate, 5 reported EPS (actual), 6 surprise = actual - estimate, 7 surprise % = surprise / |estimate| * 100,
    8 NOT stored (not established), 9 report link.
* 9-cell rows (upcoming days): 0-3 as above, 4 EPS estimate, 5 always ``--`` (no report yet), 6 and 7 NOT stored
  (not established), 8 report link.

Evidence: all 64 reported rows of the two past-day fixtures satisfy ``cell5 - cell4 == cell6`` and
``cell6 / |cell4| * 100 == cell7`` (0 mismatches). Examples: BBY 1.48 / 1.62 / +0.14 / +9.46%;
KSS -0.01 / 0.32 / +0.33 / +3,300.00% (the base is |estimate|); MDT 1.34 / 1.34 / 0.00 / 0.00%.
The public calendar page does not expose the header of this table (it is rendered client-side), so the labels rest on
that arithmetic identity, on the upcoming-day rows, and on the market cap header of the same site. Any row whose
surprise does not reproduce from estimate and actual has its surprise fields dropped, and the rest of the row is kept.

Nothing is invented: a blank (``--``, ``NA``) cell is ``None`` and the key is absent from ``fields``. Rows without a
symbol or company, and rows of an unknown cell count, are skipped.
"""

from __future__ import annotations

import asyncio
import calendar
import html
import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

from awareness.markets.calendar.corp_merge import upsert_merged
from awareness.markets.calendar.corporate import corp_event_id
from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.http import FetchError
from awareness.markets.models import CorpEvent, ProviderRef

log = logging.getLogger(__name__)

PROVIDER = "zacks"
ZACKS_CALENDAR_URL = "https://www.zacks.com/includes/classes/z2_class_calendarfunctions_data.php"
_PAGE_SIZE = 500
_LOOKBACK_DAYS = 3
_LOOKAHEAD_DAYS = 45
_MAX_CONSECUTIVE_FAILURES = 3
ZACKS_MIN_GAP_S = (
    1.0  # brief cap: at most 1 request per second; the Fetcher's 0.4 s host pacing alone is too fast
)

_NULL_TEXT = {"", "--", "-", "NA", "N/A"}
_PAYLOAD_RE = re.compile(r"^\s*window\.app_data\s*=\s*(\{.*\})\s*;?\s*$", re.DOTALL)
_REL_RE = re.compile(r'rel="([^"]+)"')
_TITLE_RE = re.compile(r'title="([^"]*)"')
_TAG_RE = re.compile(r"<[^>]+>")
_SYMBOL_RE = re.compile(r"[A-Z0-9][A-Z0-9\-]*")
_NUMBER_RE = re.compile(r"[+-]?\d+(?:\.\d+)?")
_TIME_OF_DAY = {"bmo": "bmo", "amc": "amc"}
_SUM_TOLERANCE = 0.011  # both EPS values are shown to 2 decimals
_PCT_TOLERANCE = 0.06  # percentage points, plus 0.1 % relative


def zacks_url(day: date) -> str:
    """Calendar request for one day; the timestamp is that day's 12:00 UTC (same calendar day in US Central)."""
    ts = calendar.timegm(day.timetuple()) + 12 * 3600
    return f"{ZACKS_CALENDAR_URL}?calltype=eventscal&date={ts}&type=1&pagesize={_PAGE_SIZE}&_={ts}"


def decode_zacks_payload(text: str) -> list[list[Any]]:
    """The ``data`` rows of a ``window.app_data = {...};`` payload. Raises ``ValueError`` when the shape is wrong."""
    match = _PAYLOAD_RE.match(text)
    if match is None:
        raise ValueError("Zacks payload is not a window.app_data assignment")
    try:
        doc = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Zacks payload is not valid JSON: {exc}") from exc
    rows = doc.get("data") if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        raise ValueError("Zacks payload has no data list")
    return [row for row in rows if isinstance(row, list)]


def _text(cell: Any) -> str | None:
    """Cell text with tags removed and entities decoded; blanks and placeholders give ``None``."""
    if not isinstance(cell, str):
        return None
    text = html.unescape(_TAG_RE.sub("", cell)).strip()
    return None if text.upper() in _NULL_TEXT else text


def _number(cell: Any) -> float | None:
    text = _text(cell)
    if text is None:
        return None
    cleaned = text.replace(",", "").replace("%", "").replace("+", "").replace(" ", "")
    if not _NUMBER_RE.fullmatch(cleaned):
        return None
    return float(cleaned)


def _symbol(cell: Any) -> str | None:
    if not isinstance(cell, str):
        return None
    match = _REL_RE.search(cell)
    raw = match.group(1) if match else _text(cell)
    if raw is None:
        return None
    symbol = raw.strip().upper().replace(".", "-")
    return symbol if _SYMBOL_RE.fullmatch(symbol) else None


def _company(cell: Any) -> str | None:
    if not isinstance(cell, str):
        return None
    match = _TITLE_RE.search(cell)
    if match is not None:
        title = html.unescape(match.group(1)).strip()
        if title:
            return title
    return _text(cell)


def _time_of_day(cell: Any) -> str:
    return _TIME_OF_DAY.get((_text(cell) or "").lower(), "unknown")


def _verified_surprise(
    estimate: float | None, actual: float | None, surprise: float | None, surprise_pct: float | None
) -> tuple[float | None, float | None]:
    """Keep the surprise pair only when it reproduces from estimate and actual; otherwise drop both."""
    if estimate is None or actual is None or surprise is None:
        return None, None
    if abs((actual - estimate) - surprise) > _SUM_TOLERANCE:
        return None, None
    if surprise_pct is None:
        return surprise, None
    if estimate == 0:
        return surprise, None
    calculated = (actual - estimate) / abs(estimate) * 100
    if abs(calculated - surprise_pct) > max(_PCT_TOLERANCE, abs(calculated) * 0.001):
        return None, None
    return surprise, surprise_pct


def parse_zacks_payload(text: str, *, day: date, fetched_at: datetime, url: str) -> list[CorpEvent]:
    """Earnings events for ``day`` from one decoded calendar payload. Pure: no network, no store."""
    provider = ProviderRef(provider=PROVIDER, url=url, fetched_at=fetched_at)
    today = fetched_at.astimezone(UTC).date()
    events: list[CorpEvent] = []
    for row in decode_zacks_payload(text):
        if len(row) not in (9, 10):
            continue
        symbol = _symbol(row[0])
        company = _company(row[1])
        if symbol is None or company is None:
            continue
        estimate = _number(row[4])
        actual = _number(row[5]) if len(row) == 10 else None
        surprise, surprise_pct = (
            _verified_surprise(estimate, actual, _number(row[6]), _number(row[7]))
            if actual is not None
            else (None, None)
        )
        values = {
            "eps_estimate": estimate,
            "eps_actual": actual,
            "eps_surprise": surprise,
            "eps_surprise_pct": surprise_pct,
            "market_cap_musd": _number(row[2]),
        }
        fields = {key: value for key, value in values.items() if value is not None}
        if actual is not None:
            status = "reported"
        else:
            status = "scheduled" if day >= today else "unconfirmed"
        events.append(
            CorpEvent(
                id=corp_event_id("earnings", symbol, day),
                type="earnings",
                symbol=symbol,
                company=company,
                date=day,
                time_of_day=_time_of_day(row[3]),
                status=status,
                fields=fields,
                sources=[provider],
            )
        )
    return events


def _window(today: date) -> list[date]:
    """Business days (Mon-Fri) from ``today - 3`` to ``today + 45``, in order."""
    days: list[date] = []
    cursor = today - timedelta(days=_LOOKBACK_DAYS)
    end = today + timedelta(days=_LOOKAHEAD_DAYS)
    while cursor <= end:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


DATE_FIX_KEY = "corp.zacks.date_fix_v1"


def drop_shifted_rows(store: Any, today: date) -> int:
    """Delete earnings rows that only Zacks supplied: they were stored one day late before the noon-UTC fix.

    Rows another provider also supplied keep that provider's (more authoritative) date and stay. Runs once, after a
    successful fetch, so the corrected rows replace the removed ones in the same run.
    """
    rows = store.query_corp(today - timedelta(days=400), today + timedelta(days=400), types=["earnings"], limit=500_000)
    ids = [e.id for e in rows if e.sources and {s.provider for s in e.sources} == {PROVIDER}]
    if ids:
        store.delete_corp_events(ids)
    return len(ids)


class ZacksEarningsCollector:
    """Zacks earnings calendar, one request per business day, sequential with at least ``ZACKS_MIN_GAP_S`` between them."""

    name = "corp.zacks"
    interval_s = 3600 * 3
    lock_group: str | None = "corp"

    def __init__(self, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self._sleep = sleep

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        today = ctx.now().astimezone(UTC).date()
        notes: list[str] = []
        events: list[CorpEvent] = []
        succeeded = 0
        consecutive_failures = 0
        requested = False
        for day in _window(today):
            url = zacks_url(day)
            if requested:
                await self._sleep(ZACKS_MIN_GAP_S)
            requested = True
            try:
                result = await ctx.http.get(url, profile="bot")
                events.extend(
                    parse_zacks_payload(result.text, day=day, fetched_at=result.fetched_at, url=url)
                )
            except (FetchError, ValueError) as exc:
                consecutive_failures += 1
                notes.append(f"{day.isoformat()}: {exc}")
                if consecutive_failures >= _MAX_CONSECUTIVE_FAILURES:
                    notes.append(f"stopped after {consecutive_failures} consecutive failing days")
                    break
                continue
            consecutive_failures = 0
            succeeded += 1
        if succeeded == 0:
            raise FetchError(ZACKS_CALENDAR_URL, None, "no Zacks calendar day could be fetched")
        if not ctx.store.kv_get(DATE_FIX_KEY):
            removed = drop_shifted_rows(ctx.store, today)
            ctx.store.kv_set(DATE_FIX_KEY, {"removed": removed, "at": ctx.now().isoformat()})
            if removed:
                notes.append(f"removed {removed} Zacks-only rows stored with the old one-day date shift")
        upserted = upsert_merged(ctx.store, events) if events else 0
        return CollectorResult(items=upserted, notes=notes)
