"""``GET /earnings/history/{symbol}``: reported earnings for one symbol, newest first.

Rows come from the store: corporate ``earnings`` events from any provider (SEC 8-K item 2.02 with EPS
actuals, Zacks, Yahoo), plus, for BIST symbols, KAP financial-report disclosures (``filing`` events from
the ``corp.kap`` provider whose subject or class says "Finansal Rapor", or whose form is ``FR``). KAP rows
are read as stored and are not modified. A value no provider supplied stays null.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import Query

from awareness.markets.calendar.kap import KAP_PROVIDER, KAP_SYMBOL_SUFFIX
from awareness.markets.models import CorpEvent

ENVELOPE_PROVIDERS = ["corp.sec_earnings", "corp.zacks", "corp.yahoo", "corp.kap"]
DEFAULT_LIMIT = 12
MAX_LIMIT = 40
HISTORY_START = date(1990, 1, 1)
FINANCIAL_REPORT = "finansal rapor"


def normalise_symbol(raw: str) -> str:
    """Upper case; ``.`` becomes ``-`` (``BRK.B`` -> ``BRK-B``) except in a ``.IS`` suffix."""
    text = raw.strip().upper()
    if text.endswith(KAP_SYMBOL_SUFFIX):
        return text
    return text.replace(".", "-")


def symbol_variants(symbol: str) -> list[str]:
    """``THYAO`` also matches ``THYAO.IS``; a ``.IS`` symbol matches only itself."""
    if symbol.endswith(KAP_SYMBOL_SUFFIX):
        return [symbol]
    return [symbol, f"{symbol}{KAP_SYMBOL_SUFFIX}"]


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _surprise_pct(actual: float | None, estimate: float | None, supplied: Any) -> float | None:
    supplied_value = _number(supplied)
    if supplied_value is not None:
        return supplied_value
    if actual is None or estimate is None or estimate == 0:
        return None
    return round((actual - estimate) / abs(estimate) * 100, 2)


def _reported_at(event: CorpEvent) -> str | None:
    stored = event.fields.get("reported_at")
    if isinstance(stored, str) and stored:
        return stored
    return event.datetime_utc.isoformat() if event.datetime_utc else None


def earnings_row(event: CorpEvent) -> dict[str, Any]:
    """One earnings-history row from a stored corporate ``earnings`` event."""
    fields = event.fields
    actual = _number(fields.get("eps_actual"))
    estimate = _number(fields.get("eps_estimate"))
    sec_url = fields.get("sec_url") if isinstance(fields.get("sec_url"), str) else None
    return {
        "date": event.date.isoformat(),
        "time_of_day": event.time_of_day,
        "status": event.status,
        "reported_at": _reported_at(event),
        "fiscal_period": fields.get("fiscal_period"),
        "eps_actual": actual,
        "eps_estimate": estimate,
        "eps_surprise_pct": _surprise_pct(actual, estimate, fields.get("eps_surprise_pct")),
        "eps_actual_derived": fields.get("eps_actual_derived"),
        "revenue_actual": _number(fields.get("revenue_actual")),
        "revenue_estimate": _number(fields.get("revenue_estimate")),
        "sec_url": sec_url,
        "url": sec_url,
        "sources": [
            {"provider": s.provider, "url": s.url, "fetched_at": s.fetched_at.isoformat()}
            for s in event.sources
        ],
    }


def _is_financial_report(event: CorpEvent) -> bool:
    if not event.sources or event.sources[0].provider != KAP_PROVIDER:
        return False
    subject = str(event.fields.get("subject") or "")
    disclosure_class = str(event.fields.get("class") or "")
    form = str(event.fields.get("form") or "")
    return (
        FINANCIAL_REPORT in subject.casefold()
        or FINANCIAL_REPORT in disclosure_class.casefold()
        or form.upper() == "FR"
    )


def kap_row(event: CorpEvent) -> dict[str, Any]:
    """A KAP financial-report disclosure as a reported earnings row (the stored event is not changed)."""
    url = event.fields.get("url") if isinstance(event.fields.get("url"), str) else None
    source = event.sources[0]
    return {
        "date": event.date.isoformat(),
        "time_of_day": None,
        "status": "reported",
        "reported_at": event.datetime_utc.isoformat() if event.datetime_utc else None,
        "fiscal_period": None,
        "eps_actual": None,
        "eps_estimate": None,
        "eps_surprise_pct": None,
        "eps_actual_derived": None,
        "revenue_actual": None,
        "revenue_estimate": None,
        "sec_url": None,
        "url": url,
        "sources": [
            {"provider": source.provider, "url": source.url, "fetched_at": source.fetched_at.isoformat()}
        ],
    }


def register(router: Any, api: Any) -> None:
    @router.get("/earnings/history/{symbol}")
    def earnings_history(
        symbol: str,
        limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    ) -> dict[str, Any]:
        today = api.now().date()
        requested = normalise_symbol(symbol)
        store = api.get_store()
        rows: list[dict[str, Any]] = [
            earnings_row(event)
            for event in store.query_corp(
                HISTORY_START, today, types=["earnings"], symbols=symbol_variants(requested)
            )
        ]
        bist = symbol_variants(requested)[-1]  # THYAO -> THYAO.IS, THYAO.IS -> THYAO.IS
        rows.extend(
            kap_row(event)
            for event in store.query_corp(HISTORY_START, today, types=["filing"], symbols=[bist])
            if _is_financial_report(event)
        )
        rows.sort(key=lambda r: (r["date"], r["reported_at"] or ""), reverse=True)
        rows = rows[:limit]
        notes = [] if rows else [f"no earnings history stored for {requested}"]
        return api.envelope(
            rows,
            providers=ENVELOPE_PROVIDERS,
            filters={"symbol": requested, "limit": limit},
            notes=notes,
            count=len(rows),
        )
