"""CBOE options sentiment: put/call ratios, SKEW and VVIX (v2 spec §7.1).

Series stored as :class:`IndicatorPoint` rows (provider ``cboe``):

* ``cboe.pc.total`` / ``cboe.pc.equity`` / ``cboe.pc.index`` / ``cboe.pc.etp`` / ``cboe.pc.vix`` /
  ``cboe.pc.spx`` - daily put/call ratios from the CBOE daily market statistics page. Each point is
  stamped with the page's own ``selectedDate`` (not the requested day) at the CBOE close via
  :func:`awareness.markets.sentiment.indicators._cboe_stamp`. ``cboe.pc.total`` also carries the
  VOLUME call/put/total tables of the page in ``meta["volume"]``.
* ``cboe.skew`` / ``cboe.vvix`` - daily closes from the CBOE single-value history CSVs.

Parsers never invent values: a payload without the expected structure yields no points and a reason;
individual malformed rows are skipped and their fields stay absent.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.http import FetchError, HostCoolingDown
from awareness.markets.models import IndicatorPoint, ProviderRef
from awareness.markets.sentiment.indicators import (
    CBOE_CLOSE_TZ,
    CBOE_URL_TEMPLATE,
    _cboe_stamp,
    _dedupe,
    _float_or_none,
)

PAGE_URL_TEMPLATE = "https://www.cboe.com/us/options/market_statistics/daily/?dt={day}"
PROVIDER = "cboe"
PAGE_MIN_DATE = date(2019, 10, 7)  # the page's own minDate; nothing earlier is published there
RECENT_WANTED = 3  # missing business days fetched from the daily page per run
RECENT_WINDOW_BUSINESS_DAYS = 10  # how far back the recent scan looks for missing days
BACKFILL_PER_RUN = 30  # earlier business days fetched per run while the store is short
BACKFILL_TARGET = 250  # cboe.pc.total points wanted before backfill stops
HISTORY_KEEP_DAYS = 400  # SKEW/VVIX retained after the first full import
GRACE_DAYS = 2  # a day this recent may simply not be published yet; never recorded as non-trading
BACKFILL_CURSOR_KEY = "cboe.pc.backfill_cursor"
NONPUBLISHED_KEY = "cboe.pc.nonpublished"
NONPUBLISHED_KEEP = 400
FAILED_DAYS_KEY = "cboe.pc.failed_days"  # [day, attempts, kind] for days whose daily page keeps failing
FAILED_KEEP = 400
MAX_DAY_ATTEMPTS = 3  # failed requests for one day before it is given up (errors) or non-trading (no data)
KIND_ERROR = "error"  # the request for this day failed with an HTTP error status
KIND_OUTAGE = "outage"  # host-wide failure (transport error, timeout, HostGuard cooldown): never counts for a day
KIND_NODATA = "nodata"  # the page answered without usable put/call data

# CBOE ratio name -> indicator id (the six groups the spec binds; other products are not stored).
RATIO_INDICATORS: dict[str, str] = {
    "TOTAL PUT/CALL RATIO": "cboe.pc.total",
    "EQUITY PUT/CALL RATIO": "cboe.pc.equity",
    "INDEX PUT/CALL RATIO": "cboe.pc.index",
    "EXCHANGE TRADED PRODUCTS PUT/CALL RATIO": "cboe.pc.etp",
    "CBOE VOLATILITY INDEX (VIX) PUT/CALL RATIO": "cboe.pc.vix",
    "SPX + SPXW + SPXO PUT/CALL RATIO": "cboe.pc.spx",
}
VOLUME_GROUPS: tuple[str, ...] = ("SUM OF ALL PRODUCTS", "INDEX OPTIONS", "EQUITY OPTIONS")

_CHUNK_RE = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)')
_SELECTED_DATE_RE = re.compile(r'\s*,\s*"selectedDate"\s*:\s*"(\d{4}-\d{2}-\d{2})"')
_OPTIONS_MARKER = '"optionsData":'
_DECODER = json.JSONDecoder()


@dataclass(frozen=True)
class CboeDailySnapshot:
    """What one daily statistics page reported. ``page_date`` is None when the payload was unusable."""

    page_date: date | None
    ratios: dict[str, float] = field(default_factory=dict)  # indicator id -> ratio
    volume: dict[str, dict[str, Any]] = field(default_factory=dict)  # group -> {call, put, total}
    reason: str | None = None


# ── page parsing ──────────────────────────────────────────────────────────


def decode_rsc(html: str) -> str:
    """Concatenate the ``self.__next_f.push([1,"…"])`` string chunks of a Next.js page, unescaped."""
    return "".join(json.loads('"' + chunk + '"') for chunk in _CHUNK_RE.findall(html))


def _volume_tables(options: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    tables: dict[str, dict[str, Any]] = {}
    for group in VOLUME_GROUPS:
        rows = options.get(group)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, Mapping) and row.get("name") == "VOLUME":
                tables[group] = {key: row.get(key) for key in ("call", "put", "total")}
                break
    return tables


def parse_cboe_daily_page(html: str) -> CboeDailySnapshot:
    """Parse a CBOE daily market statistics page.

    Reads ``optionsData.ratios`` and the sibling ``selectedDate`` (the trading day the page reports).
    A payload missing either yields ``page_date=None`` (or no ratios) and a ``reason``.
    """
    try:
        full = decode_rsc(html)
        options, end = _options_object(full)
        page_date = _selected_date(full, end)
    except ValueError as exc:
        return CboeDailySnapshot(page_date=None, reason=str(exc))
    ratios = _ratios(options)
    if not ratios:
        return CboeDailySnapshot(page_date=page_date, reason="no put/call ratios in payload")
    return CboeDailySnapshot(page_date=page_date, ratios=ratios, volume=_volume_tables(options))


def _options_object(full: str) -> tuple[dict[str, Any], int]:
    """The ``optionsData`` object and the offset just past it. Raises ``ValueError`` with the reason."""
    marker = full.find(_OPTIONS_MARKER + "{")
    if marker < 0:
        raise ValueError("optionsData not found in payload")
    try:
        options, end = _DECODER.raw_decode(full, marker + len(_OPTIONS_MARKER))
    except ValueError as exc:
        raise ValueError(f"optionsData is not valid JSON: {exc}") from exc
    if not isinstance(options, dict):
        raise ValueError("optionsData is not an object")
    return options, end


def _selected_date(full: str, end: int) -> date:
    """The page's own trading day: the ``selectedDate`` that follows ``optionsData``."""
    match = _SELECTED_DATE_RE.match(full, end) or _SELECTED_DATE_RE.search(
        full, end, min(len(full), end + 400)
    )
    if match is None:
        raise ValueError("selectedDate not found in payload")
    try:
        return date.fromisoformat(match.group(1))
    except ValueError as exc:
        raise ValueError(f"selectedDate is not a date: {match.group(1)!r}") from exc


def _ratios(options: Mapping[str, Any]) -> dict[str, float]:
    """Indicator id -> ratio for the bound groups; blank, non-numeric or negative values are skipped."""
    ratios: dict[str, float] = {}
    rows = options.get("ratios")
    if not isinstance(rows, list):
        return ratios
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        indicator = RATIO_INDICATORS.get(str(row.get("name", "")).strip().upper())
        if indicator is None or indicator in ratios:
            continue
        value = _float_or_none(row.get("value"))
        if value is not None and value >= 0:
            ratios[indicator] = value
    return ratios


def daily_page_points(snapshot: CboeDailySnapshot, *, fetched_at: datetime, url: str) -> list[IndicatorPoint]:
    """Indicator points for one parsed page, stamped with the page's own date."""
    if snapshot.page_date is None or not snapshot.ratios:
        return []
    source = ProviderRef(provider=PROVIDER, url=url, fetched_at=fetched_at)
    stamp = _cboe_stamp(snapshot.page_date)
    points: list[IndicatorPoint] = []
    for indicator in RATIO_INDICATORS.values():
        if indicator not in snapshot.ratios:
            continue
        meta: dict[str, Any] = {}
        if indicator == "cboe.pc.total" and snapshot.volume:
            meta["volume"] = snapshot.volume
        points.append(
            IndicatorPoint(
                indicator=indicator, ts=stamp, value=snapshot.ratios[indicator], meta=meta, source=source
            )
        )
    return _dedupe(points)


# ── history CSV parsing ───────────────────────────────────────────────────


def parse_single_value_history_csv(
    text: str, *, indicator: str, column: str, fetched_at: datetime, url: str
) -> list[IndicatorPoint]:
    """Parse a CBOE two-column history CSV (``DATE,<column>``, MM/DD/YYYY) into daily points.

    A body whose header is not ``DATE,<column>`` raises ``ValueError`` (an HTML error page, say).
    Rows with an unparseable date or a non-positive / non-finite value are skipped.
    """
    reader = csv.reader(io.StringIO(text.lstrip("﻿")))
    header = next(reader, None)
    if (
        not header
        or len(header) < 2
        or header[0].strip().upper() != "DATE"
        or header[1].strip().upper() != column
    ):
        raise ValueError(f"unexpected CBOE CSV header for {indicator}")
    source = ProviderRef(provider=PROVIDER, url=url, fetched_at=fetched_at)
    points: list[IndicatorPoint] = []
    for record in reader:
        if len(record) < 2:
            continue
        try:
            day = datetime.strptime(record[0].strip(), "%m/%d/%Y").date()
        except ValueError:
            continue
        value = _float_or_none(record[1])
        if value is None or value <= 0:
            continue
        points.append(IndicatorPoint(indicator=indicator, ts=_cboe_stamp(day), value=value, source=source))
    return _dedupe(points)


# ── collector ─────────────────────────────────────────────────────────────


def _is_weekday(day: date) -> bool:
    return day.weekday() < 5


def _stored_days(points: Iterable[IndicatorPoint]) -> set[date]:
    """Trading days that have a stored ratio point (ts is the CBOE close, so convert back to NY)."""
    return {point.ts.astimezone(CBOE_CLOSE_TZ).date() for point in points}


def _load_nonpublished(ctx: CollectorContext) -> set[date]:
    days: set[date] = set()
    for raw in ctx.store.kv_get(NONPUBLISHED_KEY) or []:
        try:
            days.add(date.fromisoformat(str(raw)))
        except ValueError:
            continue
    return days


@dataclass
class _RunState:
    """Bookkeeping shared by the recent scan, the backfill walk and the history pass within one run."""

    ctx: CollectorContext
    today: date
    stored: set[date]
    nonpublished: set[date]
    failed: dict[date, tuple[int, str]] = field(default_factory=dict)  # day -> (failed attempts, kind)
    seen: set[date] = field(default_factory=set)  # days already requested from the daily page this run
    pages_requested: int = 0
    items: int = 0
    successes: int = 0
    notes: list[str] = field(default_factory=list)
    nonpublished_changed: bool = False
    failed_changed: bool = False
    outage: bool = False  # a host-wide failure happened this run: the backfill walk stops


def _load_failed(ctx: CollectorContext) -> dict[date, tuple[int, str]]:
    failed: dict[date, tuple[int, str]] = {}
    for raw in ctx.store.kv_get(FAILED_DAYS_KEY) or []:
        try:
            raw_day, attempts, kind = raw
            failed[date.fromisoformat(str(raw_day))] = (int(attempts), str(kind))
        except (TypeError, ValueError):
            continue
    return failed


def _given_up(state: _RunState, day: date) -> bool:
    """True when the daily page for ``day`` kept failing with request errors for MAX_DAY_ATTEMPTS runs."""
    entry = state.failed.get(day)
    return entry is not None and entry[1] == KIND_ERROR and entry[0] >= MAX_DAY_ATTEMPTS


def _resolved(state: _RunState, day: date) -> bool:
    """True when ``day`` needs no more requests: a weekend, stored, confirmed non-trading or given up."""
    if not _is_weekday(day) or day in state.stored or day in state.nonpublished:
        return True
    return _given_up(state, day)


def _record_failure(state: _RunState, day: date, kind: str) -> None:
    """Count one failed request for ``day``.

    A request error is retried until MAX_DAY_ATTEMPTS and then given up, never recorded as non-trading.
    A page without usable data is retried the same way and recorded as non-trading once it is old enough
    to be published, so a holiday is settled instead of being requested forever.
    """
    attempts = state.failed.get(day, (0, kind))[0] + 1
    state.failed_changed = True
    if (
        kind == KIND_NODATA
        and attempts >= MAX_DAY_ATTEMPTS
        and day < state.today - timedelta(days=GRACE_DAYS)
    ):
        state.failed.pop(day, None)
        state.nonpublished.add(day)
        state.nonpublished_changed = True
        return
    state.failed[day] = (attempts, kind)
    if kind == KIND_ERROR and attempts == MAX_DAY_ATTEMPTS:
        state.notes.append(f"daily {day.isoformat()}: gave up after {attempts} failed attempts")


async def _get_daily(
    state: _RunState, day: date, url: str
) -> tuple[tuple[CboeDailySnapshot, list[IndicatorPoint]] | None, str | None]:
    """One request for the daily page: ``((snapshot, points), None)``, or ``(None, failure kind)`` with a note."""
    try:
        res = await state.ctx.http.get(url, profile="bot")
    except FetchError as exc:
        state.notes.append(f"daily {day.isoformat()}: {exc}")
        if isinstance(exc, HostCoolingDown) or exc.status is None:
            state.outage = True  # an outage says nothing about this day: stop walking, retry next run
            return None, KIND_OUTAGE
        return None, KIND_ERROR
    snapshot = parse_cboe_daily_page(res.text)
    if snapshot.page_date is None or not snapshot.ratios:
        state.notes.append(f"daily {day.isoformat()}: {snapshot.reason or 'unusable daily page'}")
        return None, KIND_NODATA
    return (snapshot, daily_page_points(snapshot, fetched_at=res.fetched_at, url=url)), None


async def _fetch_day(state: _RunState, day: date) -> None:
    """Fetch and store the daily page for ``day``; the page's own date decides the stored stamp.

    A page that reports another date for an old requested day is re-requested once in this run. Only
    when the repeat reports another date as well is ``day`` recorded as non-trading. Every failed request
    counts as an attempt for ``day``; until the day is stored, confirmed non-trading or given up, it stays
    missing and is requested again on a later run.
    """
    state.seen.add(day)
    state.pages_requested += 1
    url = PAGE_URL_TEMPLATE.format(day=day.isoformat())
    first, kind = await _get_daily(state, day, url)
    if first is None:
        if kind != KIND_OUTAGE:
            _record_failure(state, day, kind or KIND_ERROR)
        return
    snapshot, points = first
    state.items += state.ctx.store.upsert_indicator_points(points)
    state.successes += 1
    state.stored.add(snapshot.page_date)
    if _is_old_mismatch(state, day, snapshot.page_date):
        state.pages_requested += 1
        confirm, confirm_kind = await _get_daily(state, day, url)
        if confirm is None:
            if confirm_kind != KIND_OUTAGE:
                _record_failure(state, day, confirm_kind or KIND_ERROR)
        else:
            confirmed, confirmed_points = confirm
            if confirmed.page_date != snapshot.page_date:
                state.items += state.ctx.store.upsert_indicator_points(confirmed_points)
                state.stored.add(confirmed.page_date)
            if _is_old_mismatch(state, day, confirmed.page_date):
                # The page shows another trading day twice for a requested non-trading day: remember it, don't re-ask.
                state.nonpublished.add(day)
                state.nonpublished_changed = True
    if day in state.stored or day in state.nonpublished:
        if state.failed.pop(day, None) is not None:
            state.failed_changed = True


def _is_old_mismatch(state: _RunState, day: date, page_date: date) -> bool:
    """True when the page reports another day for a requested day old enough to be settled."""
    return (
        page_date != day and day < state.today - timedelta(days=GRACE_DAYS) and day not in state.nonpublished
    )


def _recent_missing(state: _RunState) -> list[date]:
    """Up to :data:`RECENT_WANTED` business days before today that are not resolved yet.

    Today is excluded: the day's close is not published before the market shuts.
    """
    missing: list[date] = []
    day = state.today
    examined = 0
    while len(missing) < RECENT_WANTED and examined < RECENT_WINDOW_BUSINESS_DAYS:
        day -= timedelta(days=1)
        if not _is_weekday(day):
            continue
        examined += 1
        if not _resolved(state, day):
            missing.append(day)
    return missing


async def _backfill(state: _RunState) -> tuple[date, date | None]:
    """Walk backwards from the kv cursor, fetching up to BACKFILL_PER_RUN unresolved business days.

    The cursor only moves over resolved days (stored, confirmed non-trading, given up, or weekends). A day
    still unresolved after its request stops the cursor above it, so the next run starts there and requests
    it again. The walk continues below it within this run's budget. Returns the new cursor and the
    unresolved day that stopped it (None when nothing is pending).
    """
    store = state.ctx.store
    raw = store.kv_get(BACKFILL_CURSOR_KEY)
    if raw:
        start = date.fromisoformat(str(raw))
    elif state.stored:
        start = min(state.stored)
    else:
        start = state.today
    frontier = start
    blocked: date | None = None
    fetched = 0
    day = start - timedelta(days=1)
    while fetched < BACKFILL_PER_RUN and day >= PAGE_MIN_DATE and not state.outage:
        if not _resolved(state, day) and day not in state.seen:
            await _fetch_day(state, day)
            fetched += 1
        if _resolved(state, day):
            if blocked is None:
                frontier = day
        elif blocked is None:
            blocked = day
        day -= timedelta(days=1)
    if frontier != start:
        store.kv_set(BACKFILL_CURSOR_KEY, frontier.isoformat())
    return frontier, blocked


async def _history(state: _RunState, now: datetime) -> None:
    """SKEW and VVIX daily history: everything on the first import, the last 400 days afterwards."""
    ctx = state.ctx
    for series, indicator in (("SKEW", "cboe.skew"), ("VVIX", "cboe.vvix")):
        url = CBOE_URL_TEMPLATE.format(name=series)
        first_import = ctx.store.latest_indicator(indicator) is None
        try:
            res = await ctx.http.get(url, profile="bot")
            points = parse_single_value_history_csv(
                res.text, indicator=indicator, column=series, fetched_at=res.fetched_at, url=url
            )
            if not first_import:
                cutoff = now - timedelta(days=HISTORY_KEEP_DAYS)
                points = [point for point in points if point.ts >= cutoff]
            if not points:
                raise ValueError("no usable rows")
        except (FetchError, ValueError) as exc:
            state.notes.append(f"{series}: {exc}")
            continue
        state.items += ctx.store.upsert_indicator_points(points)
        state.successes += 1


class CboeOptionsCollector:
    """CBOE put/call ratios (daily page), SKEW and VVIX (history CSVs).

    Each run: up to :data:`RECENT_WANTED` unresolved business days from the daily page, a bounded backfill
    walk while fewer than :data:`BACKFILL_TARGET` ``cboe.pc.total`` points are stored, and the SKEW/VVIX
    history. A day whose page failed is requested again on later runs until it is stored, confirmed
    non-trading or given up. A failing request is a note; when every request of the run fails the collector
    raises :class:`FetchError` so the scheduler records provider health.
    """

    name = "sent.cboe_options"
    interval_s = 21600
    lock_group: str | None = None

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        now = ctx.now().astimezone(UTC)
        ratio_points = ctx.store.query_indicator("cboe.pc.total")
        state = _RunState(
            ctx=ctx,
            today=now.date(),
            stored=_stored_days(ratio_points),
            nonpublished=_load_nonpublished(ctx),
            failed=_load_failed(ctx),
        )

        for day in _recent_missing(state):
            await _fetch_day(state, day)

        if len(ratio_points) < BACKFILL_TARGET:
            before = state.pages_requested
            cursor, blocked = await _backfill(state)
            note = f"backfill: {state.pages_requested - before} extra day(s) fetched, cursor {cursor.isoformat()}"
            if blocked is not None:
                note += f"; stalled at {blocked.isoformat()}, requested again next run"
            state.notes.append(note)

        if state.nonpublished_changed:
            kept = sorted(state.nonpublished)[-NONPUBLISHED_KEEP:]
            ctx.store.kv_set(NONPUBLISHED_KEY, [day.isoformat() for day in kept])
        if state.failed_changed:
            kept_failed = sorted(state.failed.items())[-FAILED_KEEP:]
            ctx.store.kv_set(
                FAILED_DAYS_KEY, [[day.isoformat(), attempts, kind] for day, (attempts, kind) in kept_failed]
            )

        await _history(state, now)

        if state.successes == 0:
            raise FetchError(
                PAGE_URL_TEMPLATE.format(day=state.today.isoformat()),
                None,
                "all CBOE requests failed: " + "; ".join(state.notes),
            )
        return CollectorResult(items=state.items, notes=state.notes)
