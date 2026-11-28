"""Per-symbol corporate data from Yahoo Finance ``quoteSummary`` (v2, unofficial public endpoint).

Owner-approved source, used with the honest client: the bot User-Agent (``settings.bot_user_agent``), a cookie +
crumb pair cached in memory for six hours, one request per symbol paced at one second.

UA ruling (open): on 2026-11-29 the bot UA got HTTP 429 on the crumb call in three probe rounds spaced about 40 s
apart (plus one earlier probe), while the browser UA got HTTP 200 in the same rounds. The original brief pre-selected
the browser profile. A browser UA used to pass a 429 is an identity switch, not the honest client, and the owner has
not ruled on it for this host. Until an explicit owner ruling says otherwise, the bot UA is used and every 429 is
recorded as a failure (no UA switch, no retry under another identity). If the owner accepts the browser UA, this
module's ``_default_client`` call site is the only change needed. The probe is a throwaway script, not part of the
repository.

``parse_quote_summary`` is pure: decoded payload -> :class:`CorpEvent` records. Unknown values stay ``None``;
a stale date (earnings more than one day in the past, ex-dividend more than seven days in the past) is skipped
and noted, never moved forward. A 401/403/429 that persists after one crumb refresh stops the run with
:class:`FetchError`: there is no workaround.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx

from awareness.markets.calendar.corp_merge import upsert_merged
from awareness.markets.calendar.corporate import corp_event_id
from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.http import FetchError
from awareness.markets.models import CorpEvent, ProviderRef

log = logging.getLogger(__name__)

PROVIDER = "yahoo"
COOKIE_URL = "https://fc.yahoo.com"
CRUMB_URL = "https://query2.finance.yahoo.com/v1/test/getcrumb"
QUOTE_SUMMARY_URL = "https://query2.finance.yahoo.com/v10/finance/quoteSummary"
MODULES = "calendarEvents,earnings,earningsHistory,summaryDetail,price"
CRUMB_TTL_S = 6 * 3600
PACE_S = 1.0
TIMEOUT_S = 15.0
SYMBOL_CAP = 150
CURSOR_KEY = "yahoo.cursor"
LOOKAHEAD_DAYS = 14
MARKET_CAP_FLOOR = 10_000_000_000
STALE_EARNINGS_DAYS = 1
DIVIDEND_LOOKBACK_DAYS = 7
_REFUSED = frozenset({401, 403, 429})

_CRYPTO = frozenset(
    {"BTC", "ETH", "SOL", "XRP", "ADA", "DOGE", "BNB", "LTC", "AVAX", "DOT", "LINK", "USDT", "USDC", "MATIC"}
)
_CRYPTO_SUFFIXES = ("-USD", "-USDT", "-USDC", "-EUR", "-BTC", "-ETH")
_SYMBOL_RE = re.compile(r"[A-Z0-9]{1,10}(?:[-.][A-Z0-9]{1,5})?")

Sleep = Callable[[float], Awaitable[None]]
ClientFactory = Callable[[str], httpx.AsyncClient]


def yahoo_symbol(symbol: str) -> str:
    """Yahoo's spelling of an equity symbol (``BRK-B``, ``THYAO.IS``); ``""`` for crypto, indices and FX."""
    text = (symbol or "").strip().upper()
    if not text or text.startswith("^") or any(ch in text for ch in "=/:"):
        return ""
    if text in _CRYPTO or text.endswith(_CRYPTO_SUFFIXES):
        return ""
    if not _SYMBOL_RE.fullmatch(text):
        return ""
    return text


def _node(parent: Any, key: str) -> Any:
    return parent.get(key) if isinstance(parent, dict) else None


def _first(value: Any) -> dict[str, Any] | None:
    if isinstance(value, list) and value and isinstance(value[0], dict):
        return value[0]
    return None


def _raw(node: Any) -> int | float | None:
    """Yahoo wraps values as ``{"raw": 2.91, "fmt": "2.91"}``; empty ``{}`` and missing values give ``None``."""
    if not isinstance(node, dict):
        return None
    value = node.get("raw")
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value


def _epoch_utc(value: Any) -> datetime | None:
    if value is None or isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return datetime.fromtimestamp(float(value), UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _result(payload: Any) -> dict[str, Any] | None:
    quote_summary = _node(payload, "quoteSummary")
    results = _node(quote_summary, "result")
    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        return None
    return results[0]


def _eps_history(result: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    history = _node(_node(result, "earningsHistory"), "history")
    for item in history if isinstance(history, list) else []:
        if not isinstance(item, dict):
            continue
        quarter_end = _epoch_utc(_raw(_node(item, "quarter")))
        surprise = _raw(_node(item, "surprisePercent"))
        period = _node(item, "period")
        rows.append(
            {
                "period": period if isinstance(period, str) else None,
                "quarter_end": quarter_end.date().isoformat() if quarter_end else None,
                "eps_actual": _raw(_node(item, "epsActual")),
                "eps_estimate": _raw(_node(item, "epsEstimate")),
                # Yahoo's surprisePercent.raw is a fraction (0.0634 is shown as 6.34%).
                "surprise_pct": round(float(surprise) * 100, 4) if surprise is not None else None,
            }
        )
    return rows


def _earnings_event(
    calendar: Any,
    *,
    symbol: str,
    company: str = "",
    provider: ProviderRef,
    today: date,
    history: list[dict[str, Any]],
    notes: list[str],
) -> CorpEvent | None:
    earnings = _node(calendar, "earnings")
    when = _epoch_utc(_raw(_first(_node(earnings, "earningsDate"))))
    if when is None:
        notes.append(f"{symbol}: no earnings date")
        return None
    day = when.date()
    if day < today - timedelta(days=STALE_EARNINGS_DAYS):
        notes.append(f"{symbol}: earnings date {day.isoformat()} is in the past, skipped")
        return None
    flag = _node(earnings, "isEarningsDateEstimate")
    if isinstance(flag, bool):
        status = "estimated" if flag else "confirmed"
        date_confirmed: bool | None = not flag
    else:
        status = "scheduled"
        date_confirmed = None
    call_at = _epoch_utc(_raw(_first(_node(earnings, "earningsCallDate"))))
    fields: dict[str, Any] = {
        "eps_estimate": _raw(_node(earnings, "earningsAverage")),
        "eps_estimate_low": _raw(_node(earnings, "earningsLow")),
        "eps_estimate_high": _raw(_node(earnings, "earningsHigh")),
        "revenue_estimate": _raw(_node(earnings, "revenueAverage")),
        "revenue_estimate_low": _raw(_node(earnings, "revenueLow")),
        "revenue_estimate_high": _raw(_node(earnings, "revenueHigh")),
        "date_confirmed": date_confirmed,
        "earnings_call_at": call_at.isoformat() if call_at else None,
    }
    if history:
        fields["eps_history"] = history
    return CorpEvent(
        id=corp_event_id("earnings", symbol, day),
        type="earnings",
        symbol=symbol,
        company=company,  # from the price module; "" when absent so another provider's name wins on merge
        date=day,
        status=status,
        fields=fields,
        sources=[provider],
        updated_at=provider.fetched_at,
    )


def _dividend_event(
    calendar: Any,
    summary: Any,
    *,
    symbol: str,
    company: str = "",
    provider: ProviderRef,
    today: date,
    notes: list[str],
) -> CorpEvent | None:
    ex_raw = _raw(_node(calendar, "exDividendDate"))
    if ex_raw is None:
        ex_raw = _raw(_node(summary, "exDividendDate"))
    ex_when = _epoch_utc(ex_raw)
    if ex_when is None:
        return None
    ex_day = ex_when.date()
    if ex_day < today - timedelta(days=DIVIDEND_LOOKBACK_DAYS):
        notes.append(f"{symbol}: ex-dividend date {ex_day.isoformat()} is too old, skipped")
        return None
    pay_raw = _raw(_node(calendar, "dividendDate"))
    if pay_raw is None:
        pay_raw = _raw(_node(summary, "dividendDate"))
    pay_when = _epoch_utc(pay_raw)
    fields: dict[str, Any] = {
        "ex_date": ex_day.isoformat(),
        "pay_date": pay_when.date().isoformat() if pay_when else None,
        "annual_rate": _raw(_node(summary, "dividendRate")),
        "yield": _raw(_node(summary, "dividendYield")),
    }
    return CorpEvent(
        id=corp_event_id("dividend", symbol, ex_day, PROVIDER),
        type="dividend",
        symbol=symbol,
        company=company,
        date=ex_day,
        status="confirmed",
        fields=fields,
        sources=[provider],
        updated_at=provider.fetched_at,
    )


def _company_name(result: Any) -> str:
    """Company name from the ``price`` module (longName, else shortName); "" when Yahoo gave none."""
    price = _node(result, "price")
    for key in ("longName", "shortName"):
        value = _node(price, key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _parse(
    payload: Any, *, symbol: str, fetched_at: datetime, url: str, today: date
) -> tuple[list[CorpEvent], list[str]]:
    notes: list[str] = []
    result = _result(payload)
    if result is None:
        notes.append(f"{symbol}: no quoteSummary result")
        return [], notes
    provider = ProviderRef(provider=PROVIDER, url=url, fetched_at=fetched_at)
    calendar = _node(result, "calendarEvents")
    history = _eps_history(result)
    company = _company_name(result)
    events: list[CorpEvent] = []
    earnings = _earnings_event(
        calendar, symbol=symbol, company=company, provider=provider, today=today, history=history, notes=notes
    )
    if earnings is not None:
        events.append(earnings)
    elif history:
        notes.append(f"{symbol}: {len(history)} past quarters not stored (no upcoming earnings event)")
    dividend = _dividend_event(
        calendar, _node(result, "summaryDetail"), symbol=symbol, company=company, provider=provider, today=today,
        notes=notes,
    )
    if dividend is not None:
        events.append(dividend)
    return events, notes


def parse_quote_summary(
    payload: dict[str, Any], *, symbol: str, fetched_at: datetime, url: str, today: date
) -> list[CorpEvent]:
    """Corporate events for one symbol from a decoded ``quoteSummary`` payload. Pure; notes are dropped."""
    events, _notes = _parse(payload, symbol=symbol, fetched_at=fetched_at, url=url, today=today)
    return events


def _window(items: Sequence[str], start: int, room: int) -> list[str]:
    """``room`` consecutive items from ``start``, wrapping around (the rotation of the extra symbols)."""
    n = len(items)
    return [items[(start + i) % n] for i in range(min(room, n))]


def _equities(symbols: Iterable[str]) -> list[str]:
    out: list[str] = []
    for raw in symbols:
        sym = yahoo_symbol(raw)
        if sym and sym not in out:
            out.append(sym)
    return out


@dataclass(frozen=True)
class _Plan:
    fixed: list[str]  # watchlist equities, always queried (capped at SYMBOL_CAP)
    window: list[str]  # extra symbols queried this run
    rest_len: int  # total extra symbols across runs
    start: int  # cursor the window started at


def _cursor(store: Any) -> int:
    value = store.kv_get(CURSOR_KEY)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _plan(store: Any, today: date) -> _Plan:
    fixed = _equities(store.get_watchlist())[:SYMBOL_CAP]
    end = today + timedelta(days=LOOKAHEAD_DAYS)
    large = sorted(
        {
            ev.symbol
            for ev in store.query_corp(today, end, types=["earnings"])
            if ev.symbol
            and isinstance(ev.fields.get("market_cap"), int | float)
            and not isinstance(ev.fields.get("market_cap"), bool)
            and ev.fields["market_cap"] >= MARKET_CAP_FLOOR
        }
    )
    extras = [sym for sym in _equities(large) if sym not in fixed]
    room = SYMBOL_CAP - len(fixed)
    if len(extras) <= room:
        return _Plan(fixed=fixed, window=extras, rest_len=len(extras), start=0)
    start = _cursor(store) % len(extras)
    return _Plan(fixed=fixed, window=_window(extras, start, room), rest_len=len(extras), start=start)


@dataclass
class _Session:
    crumb: str
    cookies: dict[str, str]
    created_at: float


class _Pace:
    """Waits ``PACE_S`` before every request except the first of a run."""

    def __init__(self, sleep: Sleep) -> None:
        self._sleep = sleep
        self._sent = False

    async def wait(self) -> None:
        if self._sent:
            await self._sleep(PACE_S)
        self._sent = True


def _valid_crumb(crumb: str) -> bool:
    return bool(crumb) and len(crumb) <= 64 and not any(ch.isspace() or ch in "<>" for ch in crumb)


async def _new_session(client: httpx.AsyncClient, pace: _Pace) -> _Session:
    try:
        await pace.wait()
        await client.get(COOKIE_URL)  # answers 404 but sets the A3 cookie; the status is not used
        await pace.wait()
        response = await client.get(CRUMB_URL)
    except httpx.TransportError as exc:
        raise FetchError(CRUMB_URL, None, f"{type(exc).__name__}: {exc}"[:300]) from exc
    crumb = response.text.strip() if response.status_code == 200 else ""
    if not _valid_crumb(crumb):
        raise FetchError(CRUMB_URL, response.status_code, "no usable crumb")
    cookies = {cookie.name: cookie.value for cookie in client.cookies.jar}
    return _Session(crumb=crumb, cookies=cookies, created_at=time.monotonic())


def _default_client(user_agent: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(headers={"User-Agent": user_agent}, follow_redirects=True, timeout=TIMEOUT_S)


class YahooCorporateCollector:
    """Yahoo ``quoteSummary`` per symbol: earnings dates and estimates, EPS history, ex-dividend dates."""

    name = "corp.yahoo"
    interval_s = 6 * 3600
    lock_group = "corp"

    def __init__(
        self,
        *,
        client_factory: ClientFactory | None = None,
        sleep: Sleep | None = None,
    ) -> None:
        self._client_factory: ClientFactory = client_factory or _default_client
        self._sleep: Sleep = sleep or asyncio.sleep
        self._session: _Session | None = None

    def _cached_session(self) -> _Session | None:
        session = self._session
        if session is not None and time.monotonic() - session.created_at < CRUMB_TTL_S:
            return session
        return None

    async def _refresh(self, client: httpx.AsyncClient, pace: _Pace) -> _Session:
        session = await _new_session(client, pace)
        self._session = session
        return session

    async def _summary(
        self, client: httpx.AsyncClient, pace: _Pace, session: _Session, symbol: str
    ) -> tuple[Any, int, _Session]:
        """Decoded payload (or None), the HTTP status, and the session in use. One crumb refresh on a refusal."""
        url = f"{QUOTE_SUMMARY_URL}/{symbol}"
        refreshed = False
        while True:
            await pace.wait()
            try:
                response = await client.get(url, params={"modules": MODULES, "crumb": session.crumb})
            except httpx.TransportError as exc:  # one symbol's timeout is a note, not the end of the run
                log.warning("yahoo quoteSummary %s failed: %s", symbol, exc)
                return None, 0, session
            if response.status_code == 200:
                try:
                    return response.json(), 200, session
                except ValueError:
                    return None, 200, session
            if response.status_code not in _REFUSED:
                return None, response.status_code, session
            if refreshed:
                raise FetchError(url, response.status_code, "refused again after a crumb refresh")
            refreshed = True
            session = await self._refresh(client, pace)

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        now = ctx.now().astimezone(UTC)
        today = now.date()
        plan = _plan(ctx.store, today)
        symbols = plan.fixed + plan.window
        if not symbols:
            return CollectorResult(items=0, notes=["no equity symbols to query"])

        notes: list[str] = []
        events: list[CorpEvent] = []
        pace = _Pace(self._sleep)
        successes = 0
        processed = 0
        last_status = 0
        client = self._client_factory(ctx.settings.bot_user_agent)
        try:
            async with client:
                session = self._cached_session()
                if session is None:
                    session = await self._refresh(client, pace)
                else:
                    for name, value in session.cookies.items():
                        client.cookies.set(name, value)
                for symbol in symbols:
                    payload, status, session = await self._summary(client, pace, session, symbol)
                    processed += 1
                    if payload is None:
                        last_status = status
                        notes.append(f"{symbol}: HTTP {status}")
                        continue
                    if _result(payload) is None:
                        # HTTP 200 with a null or error quoteSummary result is a failed symbol, not a success.
                        notes.append(f"{symbol}: HTTP {status} without a quoteSummary result")
                        continue
                    successes += 1
                    parsed, symbol_notes = _parse(
                        payload,
                        symbol=symbol,
                        fetched_at=now,
                        url=f"{QUOTE_SUMMARY_URL}/{symbol}",
                        today=today,
                    )
                    events.extend(parsed)
                    notes.extend(symbol_notes)
        finally:
            if events:
                upsert_merged(ctx.store, events)
            if plan.rest_len > len(plan.window):
                extras_done = max(0, processed - len(plan.fixed))
                ctx.store.kv_set(CURSOR_KEY, (plan.start + extras_done) % plan.rest_len)

        if successes == 0:
            raise FetchError(QUOTE_SUMMARY_URL, last_status or None, "no quoteSummary request succeeded")
        return CollectorResult(items=len(events), notes=notes)


__all__ = [
    "PROVIDER",
    "YahooCorporateCollector",
    "parse_quote_summary",
    "yahoo_symbol",
]
