"""Zacks dividend and split calendars: market-wide US corporate actions per day (honest client, UA only).

Same endpoint and request shape as the earnings calendar (``zacks.py``), different ``type``:

* ``type=5`` dividends, keyed by ex-dividend date. Verified columns (2026-12-01 live sample, 107 rows, every row's
  column 5 equals the requested day): 0 symbol (``rel``), 1 company (``title``), 2 market cap $M, 3 amount per
  payment (``$0.53``), 4 indicated annual yield (``2.17%``), 5 ex-dividend date (M/D/YY), 6 last price,
  7 payable date (M/D/YY).
* ``type=4`` splits, keyed by the split's ex date. Columns: 0 symbol, 1 company, 2 market cap $M, 3 not
  established (always ``--`` in the samples, NOT stored), 4 split factor ``new:old`` as Zacks writes it
  (``1.05:1`` = 5 % stock dividend, ``.0555556:1`` = 1-for-18 reverse split).

Ids match the Nasdaq parser's (``dividend``: symbol + ex date + amount; ``split``: symbol + date + factor), so a
dividend both providers list merges into one row (``corp_merge``). Nasdaq refuses this client since 2026-11-09, which
froze the dividend/split calendar; this collector keeps it current.
"""

from __future__ import annotations

import asyncio
import calendar
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

from awareness.markets.calendar.corp_merge import upsert_merged
from awareness.markets.calendar.corporate import corp_event_id, parse_split_ratio
from awareness.markets.calendar.zacks import (
    PROVIDER,
    ZACKS_CALENDAR_URL,
    ZACKS_MIN_GAP_S,
    _company,
    _number,
    _symbol,
    _text,
    decode_zacks_payload,
)
from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.http import FetchError
from awareness.markets.models import CorpEvent, ProviderRef

DIVIDENDS_TYPE = 5
SPLITS_TYPE = 4
LOOKBACK_DAYS = 3
LOOKAHEAD_DAYS = 30
_PAGE_SIZE = 500
_MAX_CONSECUTIVE_FAILURES = 3


def actions_url(day: date, kind: int) -> str:
    """Calendar request for one day (12:00 UTC: Zacks reads the stamp in US Central time) and one calendar type."""
    ts = calendar.timegm(day.timetuple()) + 12 * 3600
    return f"{ZACKS_CALENDAR_URL}?calltype=eventscal&date={ts}&type={kind}&pagesize={_PAGE_SIZE}&_={ts}"


def _money(cell: Any) -> float | None:
    text = _text(cell)
    return _number(text.replace("$", "")) if text else None


def _zacks_date(cell: Any) -> date | None:
    """``12/1/26`` (Zacks writes two-digit years) or ``12/01/2026``."""
    text = _text(cell)
    if text is None:
        return None
    for fmt in ("%m/%d/%y", "%m/%d/%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _iso(day: date | None) -> str | None:
    return day.isoformat() if day else None


def parse_zacks_dividends(text: str, *, day: date, fetched_at: datetime, url: str) -> list[CorpEvent]:
    """Dividends going ex on ``day``. Rows without an amount, or whose ex date is not ``day``, are skipped."""
    provider = ProviderRef(provider=PROVIDER, url=url, fetched_at=fetched_at)
    events: list[CorpEvent] = []
    for row in decode_zacks_payload(text):
        if len(row) != 8:
            continue
        symbol, company = _symbol(row[0]), _company(row[1])
        ex_date = _zacks_date(row[5])
        amount = _money(row[3])
        if symbol is None or company is None or amount is None or ex_date != day:
            continue
        values = {
            "amount": amount,
            "yield_pct": _number(row[4]),
            "pay_date": _iso(_zacks_date(row[7])),
            "price": _money(row[6]),
            "market_cap_musd": _number(row[2]),
        }
        events.append(
            CorpEvent(
                id=corp_event_id("dividend", symbol, ex_date, repr(amount)),
                type="dividend",
                symbol=symbol,
                company=company,
                date=ex_date,
                status="confirmed",
                fields={k: v for k, v in values.items() if v is not None},
                sources=[provider],
            )
        )
    return events


def parse_zacks_splits(text: str, *, day: date, fetched_at: datetime, url: str) -> list[CorpEvent]:
    """Splits with ``day`` as their date; ``completed`` once the day has passed."""
    provider = ProviderRef(provider=PROVIDER, url=url, fetched_at=fetched_at)
    today = fetched_at.astimezone(UTC).date()
    events: list[CorpEvent] = []
    for row in decode_zacks_payload(text):
        if len(row) != 5:
            continue
        symbol, company = _symbol(row[0]), _company(row[1])
        ratio_raw = _text(row[4])
        if symbol is None or company is None or ratio_raw is None:
            continue
        normalized = ("0" + ratio_raw) if ratio_raw.startswith(".") else ratio_raw
        parsed = parse_split_ratio(normalized)
        values = {
            "ratio": ratio_raw,
            "ratio_first": parsed[0] if parsed else None,
            "ratio_second": parsed[1] if parsed else None,
            "kind": None if parsed is None else ("reverse" if parsed[0] < parsed[1] else "forward"),
            "market_cap_musd": _number(row[2]),
        }
        events.append(
            CorpEvent(
                id=corp_event_id("split", symbol, day, ratio_raw),
                type="split",
                symbol=symbol,
                company=company,
                date=day,
                status="scheduled" if day >= today else "completed",
                fields={k: v for k, v in values.items() if v is not None},
                sources=[provider],
            )
        )
    return events


def _window(today: date) -> list[date]:
    days, cursor = [], today - timedelta(days=LOOKBACK_DAYS)
    while cursor <= today + timedelta(days=LOOKAHEAD_DAYS):
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


class ZacksCorporateActionsCollector:
    """US dividends (by ex date) and splits for the next month from Zacks, one request per day and type."""

    name = "corp.zacks_actions"
    interval_s = 12 * 3600
    lock_group: str | None = "corp"

    def __init__(self, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self._sleep = sleep

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        today = ctx.now().astimezone(UTC).date()
        events: list[CorpEvent] = []
        notes: list[str] = []
        succeeded = failures = 0
        first = True
        parsers = ((DIVIDENDS_TYPE, parse_zacks_dividends), (SPLITS_TYPE, parse_zacks_splits))
        for day in _window(today):
            for kind, parser in parsers:
                if not first:
                    await self._sleep(ZACKS_MIN_GAP_S)
                first = False
                url = actions_url(day, kind)
                try:
                    result = await ctx.http.get(url, profile="bot")
                    events.extend(parser(result.text, day=day, fetched_at=result.fetched_at, url=url))
                except (FetchError, ValueError) as exc:
                    failures += 1
                    notes.append(f"{day.isoformat()} type {kind}: {exc}")
                    if failures >= _MAX_CONSECUTIVE_FAILURES:
                        notes.append(f"stopped after {failures} consecutive failures")
                        break
                    continue
                failures = 0
                succeeded += 1
            if failures >= _MAX_CONSECUTIVE_FAILURES:
                break
        if succeeded == 0:
            raise FetchError(ZACKS_CALENDAR_URL, None, "no Zacks dividend/split day could be fetched")
        stored = upsert_merged(ctx.store, events) if events else 0
        dividends = sum(1 for e in events if e.type == "dividend")
        notes.insert(0, f"dividends={dividends} splits={len(events) - dividends}")
        return CollectorResult(items=stored, notes=notes)


__all__ = [
    "ZacksCorporateActionsCollector",
    "actions_url",
    "parse_zacks_dividends",
    "parse_zacks_splits",
]
