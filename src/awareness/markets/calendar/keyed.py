"""Optional-key corporate calendars: Alpha Vantage and Finnhub (v2 spec §2(3), §6).

Both collectors are scheduled only when their key is configured (``enabled``); without a key nothing is
fetched and nothing is invented. Each run makes a fixed, small number of requests:

* Alpha Vantage (free tier, 25 requests/day): every 12 h, exactly two CSV calls (earnings, IPO).
  Error payloads arrive as HTTP 200 JSON (``Information`` / ``Note`` / ``Error Message``) and raise.
* Finnhub (free tier, 60 requests/min): every 6 h, two JSON calls (earnings and IPO) over today-7 … today+30.

The key is sent only as a query parameter. It is never logged, and ``ProviderRef.url``, notes and raised
errors carry the URL with the key replaced by ``***``.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import math
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any

from awareness.markets.calendar.corp_merge import upsert_merged
from awareness.markets.calendar.corporate import corp_event_id, parse_us_date
from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.config import MarketsSettings
from awareness.markets.http import FetchError, FetchResult
from awareness.markets.models import CorpEvent, ProviderRef

ALPHAVANTAGE_PROVIDER = "alphavantage"
ALPHAVANTAGE_URL = "https://www.alphavantage.co/query"
ALPHAVANTAGE_EARNINGS_COLUMNS = (
    "symbol",
    "name",
    "reportDate",
    "fiscalDateEnding",
    "estimate",
    "currency",
    "timeOfTheDay",
)
ALPHAVANTAGE_IPO_COLUMNS = (
    "symbol",
    "name",
    "ipoDate",
    "priceRangeLow",
    "priceRangeHigh",
    "currency",
    "exchange",
)
ALPHAVANTAGE_TIME_OF_DAY = {"pre-market": "bmo", "post-market": "amc"}
ALPHAVANTAGE_ERROR_KEYS = ("Information", "Note", "Error Message")

FINNHUB_PROVIDER = "finnhub"
FINNHUB_CALENDAR_URL = "https://finnhub.io/api/v1/calendar"
FINNHUB_DAYS_BACK = 7
FINNHUB_DAYS_AHEAD = 30
FINNHUB_TIME_OF_DAY = {"bmo", "amc", "dmh"}
FINNHUB_IPO_STATUS = {"priced": "priced", "expected": "scheduled", "filed": "filed", "withdrawn": "withdrawn"}

REDACTED = "***"
_NOTE_LIMIT = 300

Loader = Callable[[FetchResult, str], list[CorpEvent]]


# ── pure helpers ──────────────────────────────────────────────────────────


def _text(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        number = float(value)
    else:
        text = _text(value)
        if text is None:
            return None
        try:
            number = float(text.replace(",", ""))
        except ValueError:
            return None
    return number if math.isfinite(number) else None


def _positive(value: Any) -> float | None:
    number = _number(value)
    return number if number is not None and number > 0 else None


def _integer(value: Any) -> int | None:
    number = _number(value)
    return int(number) if number is not None and number.is_integer() else None


_SHARE_CLASS = re.compile(r"^([A-Z0-9]+)\.([A-Z])$")


def _symbol(value: Any) -> str | None:
    """Upper-case symbol in the store convention: share classes use ``-`` (``BRK.B`` -> ``BRK-B``),
    while BIST codes keep their ``.IS`` suffix (``THYAO.IS`` stays as it is)."""
    text = _text(value)
    if text is None:
        return None
    upper = text.upper()
    share = _SHARE_CLASS.match(upper)
    return f"{share.group(1)}-{share.group(2)}" if share else upper


def _drop_none(fields: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in fields.items() if value is not None}


def _provider(provider: str, url: str, fetched_at: datetime) -> ProviderRef:
    return ProviderRef(provider=provider, url=url, fetched_at=fetched_at)


def _display_url(base: str, params: Mapping[str, str], redact_param: str) -> str:
    """The request URL as it may be stored or shown: the redact_param parameter value is replaced."""
    query = "&".join(
        f"{name}={REDACTED if name == redact_param else value}" for name, value in params.items()
    )
    return f"{base}?{query}"


def _scrub(text: str, key: str) -> str:
    return text.replace(key, REDACTED) if key else text


def _redact_error(exc: FetchError, key: str, url: str) -> FetchError:
    return FetchError(url, exc.status, _scrub(str(exc.message), key)[:_NOTE_LIMIT])


def _csv_rows(text: str, url: str, columns: tuple[str, ...]) -> list[dict[str, str | None]]:
    reader = csv.DictReader(io.StringIO(text))
    header = set(reader.fieldnames or ())
    if not set(columns) <= header:
        raise FetchError(url, None, "unexpected CSV header")
    return [dict(row) for row in reader if any(value for value in row.values())]


def _alphavantage_error(text: str, url: str) -> None:
    """Raise when an Alpha Vantage body is a JSON error or any other JSON instead of the documented CSV."""
    stripped = text.lstrip()
    if not stripped.startswith("{"):
        return
    try:
        payload = json.loads(stripped)
    except ValueError as exc:
        raise FetchError(url, None, "alphavantage returned malformed JSON") from exc
    if isinstance(payload, dict):
        for key in ALPHAVANTAGE_ERROR_KEYS:
            if key in payload:
                raise FetchError(url, None, str(payload[key]))
    raise FetchError(url, None, "alphavantage returned JSON instead of CSV")


def parse_alphavantage_earnings(text: str, *, fetched_at: datetime, url: str) -> list[CorpEvent]:
    """EARNINGS_CALENDAR CSV -> earnings events. Rows without symbol, name or reportDate are skipped."""
    provider = _provider(ALPHAVANTAGE_PROVIDER, url, fetched_at)
    events: list[CorpEvent] = []
    for row in _csv_rows(text, url, ALPHAVANTAGE_EARNINGS_COLUMNS):
        symbol = _symbol(row.get("symbol"))
        company = _text(row.get("name"))
        report_date = parse_us_date(row.get("reportDate"))
        if symbol is None or company is None or report_date is None:
            continue
        fiscal_end = parse_us_date(row.get("fiscalDateEnding"))
        time_raw = (_text(row.get("timeOfTheDay")) or "").lower()
        events.append(
            CorpEvent(
                id=corp_event_id("earnings", symbol, report_date),
                type="earnings",
                symbol=symbol,
                company=company,
                date=report_date,
                time_of_day=ALPHAVANTAGE_TIME_OF_DAY.get(time_raw, "unknown"),
                status="scheduled",
                fields=_drop_none(
                    {
                        "eps_estimate": _number(row.get("estimate")),
                        "fiscal_period_end": fiscal_end.isoformat() if fiscal_end else None,
                        "currency": _text(row.get("currency")),
                    }
                ),
                sources=[provider],
            )
        )
    return events


def parse_alphavantage_ipos(text: str, *, fetched_at: datetime, url: str) -> list[CorpEvent]:
    """IPO_CALENDAR CSV -> ipo events. A price bound of zero or less means "not set" and becomes absent."""
    provider = _provider(ALPHAVANTAGE_PROVIDER, url, fetched_at)
    events: list[CorpEvent] = []
    for row in _csv_rows(text, url, ALPHAVANTAGE_IPO_COLUMNS):
        company = _text(row.get("name"))
        ipo_date = parse_us_date(row.get("ipoDate"))
        if company is None or ipo_date is None:
            continue
        symbol = _symbol(row.get("symbol"))
        exchange = _text(row.get("exchange"))
        events.append(
            CorpEvent(
                id=corp_event_id("ipo", symbol, ipo_date, company),
                type="ipo",
                symbol=symbol,
                company=company,
                exchange=exchange,
                date=ipo_date,
                status="scheduled",
                fields=_drop_none(
                    {
                        "price_low": _positive(row.get("priceRangeLow")),
                        "price_high": _positive(row.get("priceRangeHigh")),
                        "currency": _text(row.get("currency")),
                        "exchange": exchange,
                    }
                ),
                sources=[provider],
            )
        )
    return events


def _finnhub_rows(payload: Any, key: str, url: str) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        raise FetchError(url, None, "unexpected finnhub payload")
    if key not in payload:
        raise FetchError(url, None, _text(payload.get("error")) or f"finnhub payload has no {key}")
    rows = payload[key]
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise FetchError(url, None, f"finnhub {key} is not a list")
    return [row for row in rows if isinstance(row, dict)]


def parse_finnhub_earnings(payload: Any, *, fetched_at: datetime, url: str) -> list[CorpEvent]:
    """``calendar/earnings`` payload -> earnings events. ``epsActual`` present means reported.

    Finnhub earnings rows carry no company name, so ``company`` is left blank (""): the ticker is never stored
    as a company name. ``corp_merge`` keeps the first non-empty company, so a later provider's real name fills it.
    """
    provider = _provider(FINNHUB_PROVIDER, url, fetched_at)
    events: list[CorpEvent] = []
    for row in _finnhub_rows(payload, "earningsCalendar", url):
        symbol = _symbol(row.get("symbol"))
        report_date = parse_us_date(row.get("date"))
        if symbol is None or report_date is None:
            continue
        eps_actual = _number(row.get("epsActual"))
        year = _integer(row.get("year"))
        quarter = _integer(row.get("quarter"))
        hour = (_text(row.get("hour")) or "").lower()
        events.append(
            CorpEvent(
                id=corp_event_id("earnings", symbol, report_date),
                type="earnings",
                symbol=symbol,
                company="",
                date=report_date,
                time_of_day=hour if hour in FINNHUB_TIME_OF_DAY else "unknown",
                status="reported" if eps_actual is not None else "scheduled",
                fields=_drop_none(
                    {
                        "eps_estimate": _number(row.get("epsEstimate")),
                        "eps_actual": eps_actual,
                        "revenue_estimate": _number(row.get("revenueEstimate")),
                        "revenue_actual": _number(row.get("revenueActual")),
                        "fiscal_period": f"{year}Q{quarter}" if year and quarter in (1, 2, 3, 4) else None,
                    }
                ),
                sources=[provider],
            )
        )
    return events


def parse_finnhub_ipos(payload: Any, *, fetched_at: datetime, url: str) -> list[CorpEvent]:
    """``calendar/ipo`` payload -> ipo events. Statuses are mapped by ``FINNHUB_IPO_STATUS``; a blank or unmapped
    status skips the row, because the model has no "unknown" status and no status is guessed."""
    provider = _provider(FINNHUB_PROVIDER, url, fetched_at)
    events: list[CorpEvent] = []
    for row in _finnhub_rows(payload, "ipoCalendar", url):
        company = _text(row.get("name"))
        ipo_date = parse_us_date(row.get("date"))
        if company is None or ipo_date is None:
            continue
        status = FINNHUB_IPO_STATUS.get((_text(row.get("status")) or "").lower())
        if status is None:
            continue
        symbol = _symbol(row.get("symbol"))
        exchange = _text(row.get("exchange"))
        events.append(
            CorpEvent(
                id=corp_event_id("ipo", symbol, ipo_date, company),
                type="ipo",
                symbol=symbol,
                company=company,
                exchange=exchange,
                date=ipo_date,
                status=status,
                fields=_drop_none(
                    {
                        "price": _number(row.get("price")),
                        "shares": _integer(row.get("numberOfShares")),
                        "deal_value": _number(row.get("totalSharesValue")),
                        "exchange": exchange,
                    }
                ),
                sources=[provider],
            )
        )
    return events


def _load_json(text: str, url: str) -> Any:
    try:
        return json.loads(text)
    except ValueError as exc:
        raise FetchError(url, None, "finnhub returned malformed JSON") from exc


def _alphavantage_loader(parse: Callable[..., list[CorpEvent]]) -> Loader:
    def load(result: FetchResult, url: str) -> list[CorpEvent]:
        _alphavantage_error(result.text, url)
        return parse(result.text, fetched_at=result.fetched_at, url=url)

    return load


def _finnhub_loader(parse: Callable[..., list[CorpEvent]]) -> Loader:
    def load(result: FetchResult, url: str) -> list[CorpEvent]:
        return parse(_load_json(result.text, url), fetched_at=result.fetched_at, url=url)

    return load


# httpx and httpcore log each request URL, query string included, and the provider key travels in that query
# string. While a keyed run is in progress, a filter on those two loggers replaces every active key in each
# record with REDACTED. Log levels are never changed, and the filter is removed when the last run finishes.
_HTTP_LOGGERS = ("httpx", "httpcore")
_active_secrets: set[str] = set()


class _SecretScrubber(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not _active_secrets:
            return True
        try:
            message = record.getMessage()
        except Exception:  # a broken record must still be scrubbed, not passed through
            message = str(record.msg)
        scrubbed = message
        for secret in _active_secrets:
            scrubbed = scrubbed.replace(secret, REDACTED)
        if scrubbed != message or record.args:
            record.msg = scrubbed
            record.args = ()
        return True


_SCRUBBER = _SecretScrubber()


@contextmanager
def _redacting_http_logs(secret: str) -> Iterator[None]:
    _active_secrets.add(secret)
    loggers = [logging.getLogger(name) for name in _HTTP_LOGGERS]
    for logger in loggers:
        logger.addFilter(_SCRUBBER)
    try:
        yield
    finally:
        _active_secrets.discard(secret)
        if not _active_secrets:
            for logger in loggers:
                logger.removeFilter(_SCRUBBER)


async def _run_requests(
    ctx: CollectorContext,
    *,
    provider: str,
    key: str,
    redact_param: str,
    jobs: list[tuple[str, str, dict[str, str], Loader]],
) -> CollectorResult:
    """Run each (label, base url, params, loader) job. One failing job is a note; all failing is a raise."""
    events: list[CorpEvent] = []
    notes: list[str] = []
    errors: list[FetchError] = []
    with _redacting_http_logs(key):
        for label, base, params, load in jobs:
            shown = _display_url(base, params, redact_param)
            try:
                result = await ctx.http.get(base, params=params, profile="bot")
                events.extend(load(result, shown))
            except FetchError as exc:
                redacted = _redact_error(exc, key, shown)
                errors.append(redacted)
                notes.append(f"{provider} {label} not stored: {redacted.message}")
    if errors and len(errors) == len(jobs):
        raise errors[0]
    stored = upsert_merged(ctx.store, events)
    return CollectorResult(items=stored, notes=notes)


def _clean_key(value: str | None) -> str | None:
    text = (value or "").strip()
    return text or None


class AlphaVantageCalendarCollector:
    """Alpha Vantage earnings and IPO calendars. Two requests per run, every 12 h (free tier: 25/day)."""

    name = "corp.alphavantage"
    interval_s = 43200
    lock_group: str | None = "corp"

    @classmethod
    def enabled(cls, settings: MarketsSettings) -> bool:
        return _clean_key(settings.alphavantage_api_key) is not None

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        key = _clean_key(ctx.settings.alphavantage_api_key)
        if key is None:
            return CollectorResult(notes=["alphavantage_api_key is not configured; nothing fetched"])
        jobs: list[tuple[str, str, dict[str, str], Loader]] = [
            (
                "earnings",
                ALPHAVANTAGE_URL,
                {"function": "EARNINGS_CALENDAR", "horizon": "3month", "apikey": key},
                _alphavantage_loader(parse_alphavantage_earnings),
            ),
            (
                "ipo",
                ALPHAVANTAGE_URL,
                {"function": "IPO_CALENDAR", "apikey": key},
                _alphavantage_loader(parse_alphavantage_ipos),
            ),
        ]
        return await _run_requests(
            ctx, provider=ALPHAVANTAGE_PROVIDER, key=key, redact_param="apikey", jobs=jobs
        )


class FinnhubCalendarCollector:
    """Finnhub earnings and IPO calendars over today-7 … today+30. Two requests per run, every 6 h."""

    name = "corp.finnhub"
    interval_s = 21600
    lock_group: str | None = "corp"

    @classmethod
    def enabled(cls, settings: MarketsSettings) -> bool:
        return _clean_key(settings.finnhub_api_key) is not None

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        key = _clean_key(ctx.settings.finnhub_api_key)
        if key is None:
            return CollectorResult(notes=["finnhub_api_key is not configured; nothing fetched"])
        today: date = ctx.now().astimezone(UTC).date()
        window = {
            "from": (today - timedelta(days=FINNHUB_DAYS_BACK)).isoformat(),
            "to": (today + timedelta(days=FINNHUB_DAYS_AHEAD)).isoformat(),
            "token": key,
        }
        jobs: list[tuple[str, str, dict[str, str], Loader]] = [
            (
                "earnings",
                f"{FINNHUB_CALENDAR_URL}/earnings",
                dict(window),
                _finnhub_loader(parse_finnhub_earnings),
            ),
            ("ipo", f"{FINNHUB_CALENDAR_URL}/ipo", dict(window), _finnhub_loader(parse_finnhub_ipos)),
        ]
        return await _run_requests(ctx, provider=FINNHUB_PROVIDER, key=key, redact_param="token", jobs=jobs)


__all__ = [
    "AlphaVantageCalendarCollector",
    "FinnhubCalendarCollector",
    "parse_alphavantage_earnings",
    "parse_alphavantage_ipos",
    "parse_finnhub_earnings",
    "parse_finnhub_ipos",
]
