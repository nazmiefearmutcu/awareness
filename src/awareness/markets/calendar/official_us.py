"""Official US economic data: the Census release schedule and official actuals (BLS, FRED).

``CensusIndicatorsCollector`` reads the Census economic-indicators calendar (schedule rows only).
``UsActualsCollector`` fills the ``actual`` of stored, already released US events whose title maps to
an official series in ``data/us_series.yaml``. A value is written only when the official observation
for that release's reference period exists; otherwise nothing is written.

Parsers are pure functions: decoded payload (+ fetched_at / url) in, typed records out.
"""

from __future__ import annotations

import csv
import io
import logging
import math
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import lxml.html
import yaml
from lxml import etree

from awareness.markets.calendar.econ_common import classify, display, event_id, utc_of
from awareness.markets.calendar.economic import day_bounds, store_merge
from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.config import PACKAGE_DATA_DIR
from awareness.markets.http import FetchError
from awareness.markets.models import EconEvent, ProviderRef

__all__ = [
    "BLS_V1_URL",
    "BLS_V2_URL",
    "CENSUS_CALENDAR_URL",
    "CENSUS_RSS_URL",
    "FRED_CSV_URL",
    "CensusIndicatorsCollector",
    "SeriesRule",
    "UsActualsCollector",
    "compute_actual",
    "load_series_rules",
    "match_rule",
    "parse_bls_response",
    "parse_census_calendar",
    "parse_census_rss",
    "parse_fred_csv",
]

log = logging.getLogger(__name__)

CENSUS_CALENDAR_URL = "https://www.census.gov/economic-indicators/calendar-listview.html"
CENSUS_RSS_URL = "https://www.census.gov/economic-indicators/indicator.xml"
BLS_V1_URL = "https://api.bls.gov/publicAPI/v1/timeseries/data/"
BLS_V2_URL = "https://api.bls.gov/publicAPI/v2/timeseries/data/"
FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"

NY_TZ = ZoneInfo("America/New_York")
CENSUS_PAST_DAYS = 7
CENSUS_AHEAD_DAYS = 120
ACTUAL_LOOKBACK = timedelta(days=3)
ACTUAL_SETTLE = timedelta(minutes=15)
WEEKLY_WINDOW_DAYS = 9  # a weekly reference week must end within this many days before the release
FRED_HISTORY_DAYS = 400  # enough for a 12-month comparison plus the previous period
BLS_BUDGET_KEY = "bls.requests:{day}"  # kv counter per UTC day
BLS_DAILY_BUDGET_KEYLESS = 20  # BLS v1 allows 25 requests per day; keep a margin
BLS_DAILY_BUDGET_KEYED = 450  # BLS v2 registered key allows 500 per day
BLS_MAX_SERIES_KEYLESS = 25
BLS_MAX_SERIES_KEYED = 50
BLS_MISS_BASE = timedelta(minutes=30)  # first back-off after a run without the official value
BLS_MISS_MAX = timedelta(hours=4)
BLS_MISS_KEY = "bls.miss:{event}"  # kv: {"misses": n, "last": iso} per US event id

TRANSFORMS = frozenset({"level", "diff", "pct_change", "yoy_pct"})
FREQUENCIES = frozenset({"monthly", "weekly", "quarterly"})
SOURCES = frozenset({"bls", "fred"})
SUFFIXES = frozenset({"%", "K", "M", ""})
_BLS_MONTH = re.compile(r"M(0[1-9]|1[0-2])")


@dataclass(frozen=True)
class SeriesRule:
    """One mapping from a stored event title to an official series (see ``data/us_series.yaml``)."""

    name: str
    pattern: re.Pattern[str]
    source: str  # "bls" | "fred"
    series: str
    transform: str  # "level" | "diff" | "pct_change" | "yoy_pct"
    scale: float
    decimals: int
    suffix: str  # "%" | "K" | "M" | ""
    frequency: str  # "monthly" | "weekly" | "quarterly"
    lag_periods: int


def _rule_from_entry(entry: dict[str, Any]) -> SeriesRule:
    name = str(entry.get("name") or "").strip()
    if not name:
        raise ValueError("us_series.yaml: entry without a name")
    try:
        pattern = re.compile(str(entry["pattern"]), re.IGNORECASE)
        source = str(entry["source"])
        transform = str(entry["transform"])
        frequency = str(entry["frequency"])
        suffix = str(entry.get("suffix") if entry.get("suffix") is not None else "")
        scale = float(entry["scale"])
        decimals = int(entry["decimals"])
        lag = int(entry["lag_periods"])
        series = str(entry["series"])
    except (KeyError, TypeError, ValueError, re.error) as exc:
        raise ValueError(f"us_series.yaml: invalid entry {name!r}: {exc}") from exc
    if source not in SOURCES or transform not in TRANSFORMS or frequency not in FREQUENCIES:
        raise ValueError(f"us_series.yaml: invalid source/transform/frequency in {name!r}")
    if suffix not in SUFFIXES or not math.isfinite(scale) or scale <= 0 or decimals < 0 or lag < 0:
        raise ValueError(f"us_series.yaml: invalid suffix/scale/decimals/lag in {name!r}")
    return SeriesRule(
        name=name,
        pattern=pattern,
        source=source,
        series=series,
        transform=transform,
        scale=scale,
        decimals=decimals,
        suffix=suffix,
        frequency=frequency,
        lag_periods=lag,
    )


def load_series_rules(path: Path | str | None = None) -> list[SeriesRule]:
    """Parse the series mapping file. Raises ``ValueError`` on a malformed entry (fail loudly at load)."""
    source_path = Path(path) if path is not None else PACKAGE_DATA_DIR / "us_series.yaml"
    raw = yaml.safe_load(source_path.read_text(encoding="utf-8")) or {}
    entries = raw.get("series") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        raise ValueError(f"{source_path}: expected a top-level 'series' list")
    return [_rule_from_entry(entry) for entry in entries if isinstance(entry, dict)]


def match_rule(title: str, rules: list[SeriesRule]) -> SeriesRule | None:
    """First rule whose pattern matches the event title (rules are tried in file order)."""
    text = (title or "").strip()
    for rule in rules:
        if rule.pattern.search(text):
            return rule
    return None


def parse_bls_response(payload: Any) -> dict[str, list[tuple[int, int, float]]]:
    """BLS timeseries JSON -> ``{series id: [(year, month, value), ...]}`` (monthly periods only).

    ``M13`` (annual average) and non-monthly periods are ignored. Blank or non-numeric values are dropped.
    A refused request (``status`` other than ``REQUEST_SUCCEEDED``) raises ``ValueError``.
    """
    if not isinstance(payload, dict):
        raise ValueError("unexpected BLS payload shape")
    status = str(payload.get("status") or "")
    if status != "REQUEST_SUCCEEDED":
        messages = payload.get("message") or []
        detail = "; ".join(str(m) for m in messages)[:300] if isinstance(messages, list) else ""
        raise ValueError(f"BLS refused the request ({status or 'no status'}) {detail}".strip())
    results = payload.get("Results") or {}
    out: dict[str, list[tuple[int, int, float]]] = {}
    for series in results.get("series") or []:
        if not isinstance(series, dict):
            continue
        series_id = str(series.get("seriesID") or "").strip()
        if not series_id:
            continue
        rows: set[tuple[int, int, float]] = set()
        for row in series.get("data") or []:
            if not isinstance(row, dict):
                continue
            period = str(row.get("period") or "")
            if not _BLS_MONTH.fullmatch(period):
                continue
            try:
                year = int(row["year"])
                value = float(str(row["value"]).strip())
            except (KeyError, TypeError, ValueError):
                continue
            if math.isfinite(value):
                rows.add((year, int(period[1:]), value))
        out[series_id] = sorted(rows)
    return out


def parse_fred_csv(text: str) -> list[tuple[date, float]]:
    """FRED ``fredgraph.csv`` text -> sorted ``[(observation date, value)]``; ``.`` (missing) rows are dropped."""
    reader = csv.reader(io.StringIO(text or ""))
    header = next(reader, None)
    if header is None:
        return []
    if not header or header[0].strip() not in ("observation_date", "DATE"):
        raise ValueError("unexpected FRED CSV header")
    by_date: dict[date, float] = {}
    for row in reader:
        if len(row) < 2:
            continue
        try:
            when = date.fromisoformat(row[0].strip())
        except ValueError:
            continue
        raw = row[1].strip()
        if raw in ("", "."):
            continue
        try:
            value = float(raw)
        except ValueError:
            continue
        if math.isfinite(value):
            by_date[when] = value
    return sorted(by_date.items())


def _shift_months(anchor: date, months: int) -> date:
    index = anchor.year * 12 + (anchor.month - 1) + months
    return date(index // 12, index % 12 + 1, 1)


def _reference_period(rule: SeriesRule, release: date) -> date:
    """Start date of the official period this release reports (monthly and quarterly rules)."""
    if rule.frequency == "quarterly":
        quarter_start = date(release.year, ((release.month - 1) // 3) * 3 + 1, 1)
        return _shift_months(quarter_start, -3 * rule.lag_periods)
    return _shift_months(date(release.year, release.month, 1), -rule.lag_periods)


def _previous_period(rule: SeriesRule, target: date) -> date:
    if rule.frequency == "weekly":
        return target - timedelta(days=7)
    if rule.frequency == "quarterly":
        return _shift_months(target, -3)
    return _shift_months(target, -1)


def _format(value: float, rule: SeriesRule) -> str:
    return f"{value:.{rule.decimals}f}{rule.suffix}"


def _transform(rule: SeriesRule, by_date: dict[date, float], target: date) -> float | None:
    """The unscaled value of ``rule`` at ``target``, or ``None`` when a needed earlier period is missing."""
    current = by_date[target]
    if rule.transform == "level":
        return current
    if rule.transform == "yoy_pct":
        year_ago = by_date.get(_shift_months(target, -12))
        return None if not year_ago else (current / year_ago - 1.0) * 100.0
    prior = by_date.get(_previous_period(rule, target))
    if prior is None:
        return None
    if rule.transform == "diff":
        return current - prior
    return None if prior == 0 else (current / prior - 1.0) * 100.0  # pct_change


def compute_actual(
    rule: SeriesRule, observations: list[tuple[date, float]], release_date: date
) -> tuple[str, float, str | None] | None:
    """The actual this release published, as ``(display text, stored value, unit)``, or ``None``.

    ``None`` means the official source has not published the reference period yet (or the data needed
    for the transform is missing). A stale earlier observation is never used.
    """
    by_date = {when: value for when, value in observations if math.isfinite(value)}
    if rule.frequency == "weekly":
        candidates = [when for when in by_date if 0 <= (release_date - when).days <= WEEKLY_WINDOW_DAYS]
        if not candidates:
            return None
        target = max(candidates)
    else:
        target = _reference_period(rule, release_date)
    if target not in by_date:
        return None
    raw = _transform(rule, by_date, target)
    if raw is None:
        return None
    value = round(raw * rule.scale, rule.decimals)
    if value == 0:
        value = 0.0  # no negative zero in the display or the stored value
    if not math.isfinite(value):
        return None
    return _format(value, rule), value, rule.suffix or None


# ── Census calendar ───────────────────────────────────────────────────────


def _cell_text(cell: Any) -> str:
    return " ".join(cell.text_content().split())


def parse_census_calendar(
    html: str, *, fetched_at: datetime, url: str, start: date, end: date
) -> list[EconEvent]:
    """Census economic-indicators calendar table -> US schedule events for ``start..end`` (inclusive, NY dates).

    Release date ``Month D, YYYY`` and time ``H:MM AM`` (America/New_York) become a UTC instant. A row
    without a parseable time is an all-day event at midnight UTC: no time is invented. Rows that do not
    parse are skipped.
    """
    if not html or not html.strip():
        raise ValueError("empty Census calendar page")
    doc = lxml.html.fromstring(html)
    tables = doc.xpath("//table[@id='calendar']")
    if not tables:
        raise ValueError("Census calendar table not found")
    ref = ProviderRef(provider="census", url=url, fetched_at=utc_of(fetched_at))
    out: dict[str, EconEvent] = {}
    for row in tables[0].xpath(".//tr"):
        if row.xpath("./th"):
            continue
        cells = [c for c in row.xpath("./td") if "hiden" not in (c.get("class") or "").split()]
        if len(cells) < 3:
            continue
        title = display(_cell_text(cells[0]))
        if title is None:
            continue
        try:
            release_day = datetime.strptime(_cell_text(cells[1]), "%B %d, %Y").date()
        except ValueError:
            log.debug("census: unparseable release date %r for %r", _cell_text(cells[1]), title)
            continue
        if not start <= release_day <= end:
            continue
        clock = _cell_text(cells[2])
        try:
            local_time = datetime.strptime(clock, "%I:%M %p").time()
        except ValueError:
            local_time = None
        if local_time is None:
            scheduled = datetime.combine(release_day, time(0, 0), UTC)
            all_day = True
        else:
            scheduled = datetime.combine(release_day, local_time, NY_TZ).astimezone(UTC)
            all_day = False
        period = _cell_text(cells[3]) if len(cells) > 3 else ""
        importance, category = classify(title)
        event = EconEvent(
            id=event_id("US", title, scheduled),
            country="US",
            currency="USD",
            title=title,
            category=category,
            scheduled_at=scheduled,
            all_day=all_day,
            importance=importance,
            description=f"Period covered: {period}" if period else None,
            sources=[ref],
        )
        out.setdefault(event.id, event)
    return list(out.values())


def parse_census_rss(content: bytes) -> list[tuple[str, datetime | None]]:
    """Census releases RSS -> ``[(item title, pubDate as aware UTC or None)]``. Used only to confirm releases."""
    from email.utils import parsedate_to_datetime

    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    root = etree.fromstring(content, parser=parser)
    items: list[tuple[str, datetime | None]] = []
    for item in root.iter("item"):
        title = " ".join((item.findtext("title") or "").split())
        if not title:
            continue
        stamp: datetime | None = None
        raw = item.findtext("pubDate")
        if raw:
            try:
                stamp = parsedate_to_datetime(raw).astimezone(UTC)
            except (TypeError, ValueError):
                stamp = None
        items.append((title, stamp))
    return items


# ── collectors ────────────────────────────────────────────────────────────


class CensusIndicatorsCollector:
    """Census economic-indicators release schedule for ``today-7 .. today+120`` days.

    The calendar page is the schedule source; the releases RSS is read only to report the newest
    releases in the run notes and never creates a schedule row.
    """

    name = "econ.census"
    interval_s = 21600
    lock_group: str | None = "econ"

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        now = utc_of(ctx.now())
        today = now.date()
        start_day = today - timedelta(days=CENSUS_PAST_DAYS)
        end_day = today + timedelta(days=CENSUS_AHEAD_DAYS)
        response = await ctx.http.get(CENSUS_CALENDAR_URL, profile="bot")
        incoming = parse_census_calendar(
            response.text,
            fetched_at=response.fetched_at,
            url=CENSUS_CALENDAR_URL,
            start=start_day,
            end=end_day,
        )
        notes: list[str] = []
        try:
            feed = await ctx.http.get(CENSUS_RSS_URL, profile="bot")
            items = parse_census_rss(feed.content)
            dated = [stamp for _, stamp in items if stamp is not None]
            newest = max(dated).date().isoformat() if dated else "unknown"
            notes.append(f"census RSS: {len(items)} item(s), newest pubDate {newest}")
        except (FetchError, ValueError, etree.LxmlError) as exc:
            notes.append(f"census RSS unavailable: {exc}")
        start, end = day_bounds(start_day, end_day)
        changed = store_merge(ctx, incoming, start, end, now)
        return CollectorResult(items=len(changed), notes=notes)


def _release_day(event: EconEvent) -> date:
    """Official release date of a stored US event. An all-day row is stored at midnight UTC of its release
    date, so its UTC date is the release date; a timed row is read in New York time."""
    if event.all_day:
        return event.scheduled_at.astimezone(UTC).date()
    return event.scheduled_at.astimezone(NY_TZ).date()


def _pending_events(
    ctx: CollectorContext, now: datetime, rules: list[SeriesRule]
) -> list[tuple[EconEvent, SeriesRule]]:
    """Released-window US events without an actual whose title maps to an official series."""
    events = ctx.store.query_econ(now - ACTUAL_LOOKBACK, now - ACTUAL_SETTLE, countries=["US"])
    pending: list[tuple[EconEvent, SeriesRule]] = []
    for event in events:
        if event.actual is not None or event.actual_value is not None or event.status == "cancelled":
            continue
        rule = match_rule(event.title, rules)
        if rule is not None:
            pending.append((event, rule))
    return pending


def _bls_budget_key(now: datetime) -> str:
    return BLS_BUDGET_KEY.format(day=now.date().isoformat())


def _bls_start_year(rule: SeriesRule, release: date) -> int:
    """First year the BLS request must cover for this release: its reference period and comparison base."""
    target = _reference_period(rule, release)
    if rule.transform == "level":
        base = target
    elif rule.transform == "yoy_pct":
        base = _shift_months(target, -12)
    else:
        base = _shift_months(target, -1)
    return base.year


def _bls_due(ctx: CollectorContext, now: datetime, event_id: str) -> bool:
    """False while a BLS event is cooling down after a run that did not find its official value."""
    raw = ctx.store.kv_get(BLS_MISS_KEY.format(event=event_id))
    if not isinstance(raw, dict):
        return True
    try:
        misses = max(int(raw["misses"]), 1)
        last = datetime.fromisoformat(str(raw["last"]))
    except (KeyError, TypeError, ValueError):
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    cooldown = min(BLS_MISS_BASE * (2 ** (misses - 1)), BLS_MISS_MAX)
    return now >= last + cooldown


def _bls_record_miss(ctx: CollectorContext, now: datetime, event_id: str) -> None:
    raw = ctx.store.kv_get(BLS_MISS_KEY.format(event=event_id))
    misses = 0
    if isinstance(raw, dict):
        try:
            misses = int(raw["misses"])
        except (KeyError, TypeError, ValueError):
            misses = 0
    ctx.store.kv_set(BLS_MISS_KEY.format(event=event_id), {"misses": misses + 1, "last": now.isoformat()})


async def _fetch_fred(
    ctx: CollectorContext,
    now: datetime,
    pending: list[tuple[EconEvent, SeriesRule]],
    observations: dict[tuple[str, str], list[tuple[date, float]]],
    refs: dict[tuple[str, str], ProviderRef],
    notes: list[str],
) -> tuple[int, int]:
    """Keyless FRED CSV per FRED-mapped series. Returns ``(attempts, successes)``."""
    attempts = 0
    successes = 0
    for series_id in sorted({rule.series for _, rule in pending if rule.source == "fred"}):
        attempts += 1
        cosd = (now.date() - timedelta(days=FRED_HISTORY_DAYS)).isoformat()
        url = f"{FRED_CSV_URL}?id={series_id}&cosd={cosd}"
        try:
            response = await ctx.http.get(url, profile="bot")
            observations[("fred", series_id)] = parse_fred_csv(response.text)
            refs[("fred", series_id)] = ProviderRef(provider="fred", url=url, fetched_at=response.fetched_at)
            successes += 1
        except (FetchError, ValueError) as exc:
            notes.append(f"FRED {series_id} unavailable: {exc}")
    return attempts, successes


def _build_actuals(
    ctx: CollectorContext,
    now: datetime,
    pending: list[tuple[EconEvent, SeriesRule]],
    observations: dict[tuple[str, str], list[tuple[date, float]]],
    refs: dict[tuple[str, str], ProviderRef],
    bls_ok: bool,
    bls_checked: set[str],
) -> tuple[list[EconEvent], list[str], int]:
    """Same-id actual records for pending events whose official value is ready, plus the BLS ids that filled
    and the number still waiting. Only a BLS event that was due and checked in this run (``bls_checked``) and
    stays unresolved after a successful BLS request records a miss; cooling events keep their back-off marker."""
    incoming: list[EconEvent] = []
    filled_bls: list[str] = []
    waiting = 0
    for event, rule in pending:
        key = (rule.source, rule.series)
        release = _release_day(event)
        result = compute_actual(rule, observations[key], release) if key in observations else None
        if result is None:
            if rule.source == "bls" and bls_ok and event.id in bls_checked:
                _bls_record_miss(ctx, now, event.id)
            waiting += 1
            continue
        text, value, unit = result
        if rule.source == "bls":
            filled_bls.append(event.id)
        incoming.append(
            EconEvent(
                id=event.id,
                country=event.country,
                currency=event.currency,
                title=event.title,
                category=event.category,
                scheduled_at=event.scheduled_at,
                all_day=event.all_day,
                importance=event.importance,
                actual=text,
                actual_value=value,
                unit=unit,
                sources=[refs[key]],
            )
        )
    return incoming, filled_bls, waiting


class UsActualsCollector:
    """Fills official actuals for released US events (BLS and FRED).

    BLS is one POST per run, sent only while some BLS-mapped event is due. An event whose official value
    was not found backs off (30 min, doubling, capped at 4 h), so a permanently refused event cannot use
    up the daily budget. Fill-only: values are written through ``store_merge`` with the stored event's id,
    so a value from a higher-ranked provider (or one already stored) is never overwritten.
    """

    name = "econ.us_actuals"
    interval_s = 1800
    lock_group: str | None = "econ"

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        now = utc_of(ctx.now())
        rules = load_series_rules()
        pending = _pending_events(ctx, now, rules)
        if not pending:
            return CollectorResult(items=0)

        notes: list[str] = []
        observations: dict[tuple[str, str], list[tuple[date, float]]] = {}
        refs: dict[tuple[str, str], ProviderRef] = {}
        attempts = 0
        successes = 0
        bls_ok = False

        bls_pending = [(event, rule) for event, rule in pending if rule.source == "bls"]
        bls_checked: set[str] = set()
        if bls_pending:
            due = [event for event, _ in bls_pending if _bls_due(ctx, now, event.id)]
            if due:
                bls_checked = {event.id for event in due}
                series_ids = sorted({rule.series for _, rule in bls_pending})
                needed = [_bls_start_year(rule, _release_day(event)) for event, rule in bls_pending]
                start_year = min([now.year - 1, *needed])
                got, attempted = await self._fetch_bls(ctx, now, series_ids, start_year, notes)
                if attempted:
                    attempts += 1
                if got is not None:
                    successes += 1
                    bls_ok = True
                    observations.update(got[0])
                    refs.update(got[1])
            else:
                notes.append(
                    f"{len(bls_pending)} BLS-mapped US event(s) cooling down before the next BLS request"
                )

        fred_attempts, fred_successes = await _fetch_fred(ctx, now, pending, observations, refs, notes)
        attempts += fred_attempts
        successes += fred_successes
        if attempts and not successes:
            raise FetchError(FRED_CSV_URL, None, "every official US actuals source failed")

        incoming, filled_bls, waiting = _build_actuals(
            ctx, now, pending, observations, refs, bls_ok, bls_checked
        )
        if waiting:
            notes.append(f"{waiting} mapped US event(s) await the official release")
        if not incoming:
            return CollectorResult(items=0, notes=notes)
        changed = store_merge(ctx, incoming, now - ACTUAL_LOOKBACK, now - ACTUAL_SETTLE, now)
        for filled_id in filled_bls:
            ctx.store.kv_delete(BLS_MISS_KEY.format(event=filled_id))
        return CollectorResult(items=len(changed), notes=notes)

    async def _fetch_bls(
        self, ctx: CollectorContext, now: datetime, series_ids: list[str], start_year: int, notes: list[str]
    ) -> tuple[
        tuple[dict[tuple[str, str], list[tuple[date, float]]], dict[tuple[str, str], ProviderRef]] | None,
        bool,
    ]:
        """One POST for all needed BLS series. Returns ``(result or None, whether a request was sent)``."""
        keyed = bool(ctx.settings.bls_api_key)
        url = BLS_V2_URL if keyed else BLS_V1_URL
        budget = BLS_DAILY_BUDGET_KEYED if keyed else BLS_DAILY_BUDGET_KEYLESS
        max_series = BLS_MAX_SERIES_KEYED if keyed else BLS_MAX_SERIES_KEYLESS
        budget_key = _bls_budget_key(now)
        used = int(ctx.store.kv_get(budget_key) or 0)
        if used >= budget:
            notes.append(f"BLS daily budget used ({used}/{budget}); BLS actuals deferred")
            return None, False
        if len(series_ids) > max_series:
            notes.append(
                f"BLS: {len(series_ids) - max_series} series over the per-request limit were skipped"
            )
            series_ids = series_ids[:max_series]
        # The attempt counts against the budget even when it fails.
        ctx.store.kv_set(budget_key, used + 1)
        body: dict[str, Any] = {
            "seriesid": series_ids,
            "startyear": str(min(start_year, now.year)),
            "endyear": str(now.year),
        }
        if keyed:
            body["registrationkey"] = ctx.settings.bls_api_key
        try:
            response = await ctx.http.post_json(url, json_body=body, profile="bot")
            parsed = parse_bls_response(response.json())
        except (FetchError, ValueError) as exc:
            notes.append(f"BLS unavailable: {exc}")
            return None, True
        observations: dict[tuple[str, str], list[tuple[date, float]]] = {}
        refs: dict[tuple[str, str], ProviderRef] = {}
        for series_id in series_ids:
            rows = parsed.get(series_id)
            if rows is None:
                continue
            observations[("bls", series_id)] = [(date(year, month, 1), value) for year, month, value in rows]
            refs[("bls", series_id)] = ProviderRef(provider="bls", url=url, fetched_at=response.fetched_at)
        return (observations, refs), True
