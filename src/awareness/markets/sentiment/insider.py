"""SEC Form 4 insider transactions: daily net open-market activity per symbol.

Source (keyless, SEC fair access, declared User-Agent): the company's ``data.sec.gov`` submissions JSON
(``filings.recent``) and each Form 4 XML under ``www.sec.gov/Archives``. Only the open-market codes drive the
signal: ``P`` (purchase) adds shares, ``S`` (sale) subtracts them. Every other code (``A`` award, ``M`` option
exercise, ``F`` tax withholding, ``G`` gift, ...) is counted in meta and never netted. Derivative tables are not
read.

Stored as ``insider.tx:<SYMBOL>`` points, one per transaction date (00:00 UTC) on which at least one open-market
transaction exists. ``value`` is the net shares (buy minus sell); ``meta`` carries the per-day totals.

Parsers are pure functions; the network is touched only by :class:`InsiderForm4Collector`.
"""

from __future__ import annotations

import json
import logging
import math
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.http import FetchError
from awareness.markets.models import CorpEvent, IndicatorPoint, ProviderRef, ensure_utc
from awareness.markets.ref.sec_tickers import COLLECTOR_NAME as SEC_TICKERS_COLLECTOR
from awareness.markets.ref.sec_tickers import SecIssuer, load_issuers, ticker_to_issuer

log = logging.getLogger(__name__)

PROVIDER = "sec"
COLLECTOR_NAME = "sent.insider_form4"
INDICATOR_PREFIX = "insider.tx:"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
FORM_TYPES = frozenset({"4", "4/A"})
BUY_CODE = "P"
SELL_CODE = "S"
INTERVAL_S = 6 * 3600
LOOKBACK_DAYS = 180
MAX_FILINGS_PER_COMPANY = 25
MAX_COMPANIES_PER_RUN = 40
MARKET_CAP_MIN_USD = 20_000_000_000.0
EARNINGS_WINDOW_DAYS = 30
CURSOR_KEY = "insider.cursor"
LAST_KEY_PREFIX = "insider.last:"
ALIAS_KEY_PREFIX = "insider.alias:"
DEFAULT_SUMMARY_DAYS = 90
OPEN_CODES = frozenset({BUY_CODE, SELL_CODE})


# ── value objects ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Owner:
    """A reporting owner of one Form 4. ``role`` is a short label such as ``director`` or ``CEO``."""

    name: str
    role: str | None


@dataclass(frozen=True)
class OpenRow:
    """One ``nonDerivativeTransaction`` row (any code). ``price`` is None when the filing omits it."""

    tx_date: date
    code: str
    shares: float
    price: float | None


@dataclass(frozen=True)
class Form4:
    accession: str
    url: str
    fetched_at: datetime
    issuer_cik: int | None
    owners: tuple[Owner, ...]
    rows: tuple[OpenRow, ...]
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class SubmissionRow:
    """A Form 4 (or 4/A) entry of ``filings.recent``. Rows are kept in SEC order (newest first)."""

    accession: str
    form: str
    filed: date
    primary: str | None


# ── pure parsing helpers ───────────────────────────────────────────────────


def raw_document_name(primary: str | None) -> str | None:
    """Raw XML file name behind a submissions ``primaryDocument``.

    SEC lists the XSL-rendered view (``xslF345X06/wk-form4.xml``); the raw XML is the same file name without the
    ``xslF345X0N/`` folder. A plain name is returned unchanged; a blank value gives None.
    """
    if not isinstance(primary, str) or not primary.strip():
        return None
    name = primary.strip()
    head, sep, tail = name.partition("/")
    if sep and head.lower().startswith("xsl") and tail:
        return tail
    return name


def filing_url(cik: int, accession: str, primary: str | None) -> str | None:
    """Archive URL of the raw Form 4 XML, or None when the submissions row has no primary document."""
    document = raw_document_name(primary)
    if document is None:
        return None
    return f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{document}"


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def _parse_number(value: str | None) -> float | None:
    if value is None or not value.strip():
        return None
    try:
        number = float(value.strip())
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _text(node: ET.Element, path: str) -> str | None:
    found = node.find(path)
    if found is None or found.text is None:
        return None
    text = found.text.strip()
    return text or None


def _flag(node: ET.Element, name: str) -> bool:
    return (_text(node, name) or "").lower() in {"1", "true"}


def _owner_role(relationship: ET.Element | None) -> str | None:
    if relationship is None:
        return None
    parts: list[str] = []
    if _flag(relationship, "isDirector"):
        parts.append("director")
    if _flag(relationship, "isOfficer"):
        title = _text(relationship, "officerTitle")
        parts.append(title if title and title.lower() != "see remarks" else "officer")
    if _flag(relationship, "isTenPercentOwner"):
        parts.append("10% owner")
    if not parts and _flag(relationship, "isOther"):
        parts.append("other")
    return ", ".join(parts) or None


def parse_form4(content: bytes, *, accession: str, url: str, fetched_at: datetime) -> Form4:
    """Form 4 XML (raw ``ownershipDocument``) to owners and non-derivative rows.

    Rows missing a code, date or share count are skipped with a note; the price stays None when absent.
    Raises ``ValueError`` for XML that is not an ownership document.
    """
    try:
        root = ET.fromstring(content)  # noqa: S314 - SEC-hosted XML; stdlib parser does not resolve external entities
    except ET.ParseError as exc:
        raise ValueError(f"malformed Form 4 XML: {exc}") from exc
    if root.tag != "ownershipDocument":
        raise ValueError(f"not a Form 4 ownership document (root {root.tag!r})")
    issuer_cik_text = _text(root, "issuer/issuerCik")
    issuer_cik = int(issuer_cik_text) if issuer_cik_text and issuer_cik_text.isdigit() else None

    owners: list[Owner] = []
    for node in root.findall("reportingOwner"):
        name = _text(node, "reportingOwnerId/rptOwnerName")
        if name is not None:
            owners.append(Owner(name=name, role=_owner_role(node.find("reportingOwnerRelationship"))))

    rows: list[OpenRow] = []
    notes: list[str] = []
    for position, node in enumerate(root.findall("nonDerivativeTable/nonDerivativeTransaction"), start=1):
        code = _text(node, "transactionCoding/transactionCode")
        tx_day = _parse_date(_text(node, "transactionDate/value"))
        shares = _parse_number(_text(node, "transactionAmounts/transactionShares/value"))
        if code is None or tx_day is None or shares is None:
            notes.append(f"row {position}: code, date or share count missing, skipped")
            continue
        price = _parse_number(_text(node, "transactionAmounts/transactionPricePerShare/value"))
        rows.append(OpenRow(tx_date=tx_day, code=code.upper(), shares=shares, price=price))
    return Form4(
        accession=accession,
        url=url,
        fetched_at=fetched_at,
        issuer_cik=issuer_cik,
        owners=tuple(owners),
        rows=tuple(rows),
        notes=tuple(notes),
    )


def parse_submission_rows(content: bytes) -> list[SubmissionRow]:
    """Form 4 and 4/A rows of a submissions JSON, newest first. Raises ``ValueError`` on a wrong layout."""
    payload = json.loads(content)
    if not isinstance(payload, dict) or not isinstance(payload.get("filings"), dict):
        raise ValueError("unexpected SEC submissions layout")
    recent = payload["filings"].get("recent")
    if not isinstance(recent, dict):
        raise ValueError("SEC submissions has no filings.recent")
    forms = recent.get("form") or []
    accessions = recent.get("accessionNumber") or []
    filed_dates = recent.get("filingDate") or []
    primaries = recent.get("primaryDocument") or []

    rows: list[SubmissionRow] = []
    for index, raw_form in enumerate(forms):
        if not isinstance(raw_form, str) or raw_form.strip().upper() not in FORM_TYPES:
            continue
        accession = accessions[index] if index < len(accessions) else None
        filed = _parse_date(filed_dates[index] if index < len(filed_dates) else None)
        if not isinstance(accession, str) or not accession or filed is None:
            continue
        primary = primaries[index] if index < len(primaries) and isinstance(primaries[index], str) else None
        rows.append(
            SubmissionRow(accession=accession, form=raw_form.strip().upper(), filed=filed, primary=primary)
        )
    return rows


def select_pending(
    rows: Sequence[SubmissionRow],
    *,
    last_accession: str | None,
    since: date,
    cap: int = MAX_FILINGS_PER_COMPANY,
) -> list[SubmissionRow]:
    """Filings not processed yet, oldest first, at most ``cap``.

    With a known cursor, every row newer than the cursor accession is pending. Without one (or when the cursor
    has aged out of ``filings.recent``) the pending rows are those filed on or after ``since``. Oldest-first
    order means each run advances the cursor contiguously through the backlog.
    """
    positions = {row.accession: index for index, row in enumerate(rows)}
    if last_accession is not None and last_accession in positions:
        pending = list(rows[: positions[last_accession]])
    else:
        pending = [row for row in rows if row.filed >= since]
    pending.reverse()
    return pending[:cap]


# ── aggregation ────────────────────────────────────────────────────────────


def _priced_value(rows: Iterable[OpenRow]) -> float | None:
    values = [row.shares * row.price for row in rows if row.price is not None]
    return sum(values) if values else None


def _add_optional(a: float | None, b: float | None) -> float | None:
    if a is None:
        return b
    if b is None:
        return a
    return a + b


def _unique(items: Iterable[Any]) -> list[Any]:
    out: list[Any] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


def _owner_dicts(owners: Iterable[Owner]) -> list[dict[str, Any]]:
    return [{"name": owner.name, "role": owner.role} for owner in owners]


def _owner_key(form: Form4) -> str:
    return "|".join(sorted(owner.name for owner in form.owners))


def row_key(form: Form4, row: OpenRow) -> str:
    """Identity of one transaction row across filings: reporting owners, date, code, shares and price."""
    return f"{_owner_key(form)}|{row.tx_date.isoformat()}|{row.code}|{row.shares!r}|{row.price!r}"


def _day_meta(form: Form4, day_rows: Sequence[OpenRow], keys: Sequence[str]) -> dict[str, Any]:
    """Meta fragment of one filing's new rows on one date. The caller has already removed restated rows."""
    buys = [row for row in day_rows if row.code == BUY_CODE]
    sells = [row for row in day_rows if row.code == SELL_CODE]
    other = Counter(row.code for row in day_rows if row.code not in OPEN_CODES)
    return {
        "buy_shares": sum(row.shares for row in buys),
        "sell_shares": sum(row.shares for row in sells),
        "buy_value_usd": _priced_value(buys),
        "sell_value_usd": _priced_value(sells),
        "buy_count": len(buys),
        "sell_count": len(sells),
        "buyers": [owner.name for owner in form.owners] if buys else [],
        "sellers": [owner.name for owner in form.owners] if sells else [],
        "filings": [form.accession],
        "insiders": _owner_dicts(form.owners),
        "other_codes": dict(other),
        "tx_keys": [{"key": key, "accession": form.accession} for key in keys],
    }


def _empty_meta() -> dict[str, Any]:
    return {
        "buy_shares": 0.0,
        "sell_shares": 0.0,
        "buy_value_usd": None,
        "sell_value_usd": None,
        "buy_count": 0,
        "sell_count": 0,
        "buyers": [],
        "sellers": [],
        "filings": [],
        "insiders": [],
        "other_codes": {},
        "tx_keys": [],
    }


def _merge_meta(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    base = {**_empty_meta(), **a}
    other = {**_empty_meta(), **b}
    codes: Counter[str] = Counter(base.get("other_codes") or {})
    codes.update(other.get("other_codes") or {})
    insiders = _unique_dicts([*base["insiders"], *other["insiders"]])
    return {
        "buy_shares": float(base["buy_shares"]) + float(other["buy_shares"]),
        "sell_shares": float(base["sell_shares"]) + float(other["sell_shares"]),
        "buy_value_usd": _add_optional(base["buy_value_usd"], other["buy_value_usd"]),
        "sell_value_usd": _add_optional(base["sell_value_usd"], other["sell_value_usd"]),
        "buy_count": int(base["buy_count"]) + int(other["buy_count"]),
        "sell_count": int(base["sell_count"]) + int(other["sell_count"]),
        "buyers": _unique([*base["buyers"], *other["buyers"]]),
        "sellers": _unique([*base["sellers"], *other["sellers"]]),
        "filings": _unique([*base["filings"], *other["filings"]]),
        "insiders": insiders,
        "other_codes": dict(codes),
        "tx_keys": _unique_dicts([*base.get("tx_keys", []), *other.get("tx_keys", [])]),
    }


def _unique_dicts(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


def _point(symbol: str, day: date, meta: dict[str, Any], source: ProviderRef) -> IndicatorPoint:
    return IndicatorPoint(
        indicator=f"{INDICATOR_PREFIX}{symbol}",
        ts=datetime(day.year, day.month, day.day, tzinfo=UTC),
        value=float(meta["buy_shares"]) - float(meta["sell_shares"]),
        meta=meta,
        source=source,
    )


def aggregate_points(
    symbol: str,
    forms: Sequence[Form4],
    *,
    known: Mapping[str, str] | None = None,
) -> list[IndicatorPoint]:
    """One point per transaction date with open-market activity, across the given filings.

    Each transaction row is counted once. ``known`` maps the row keys already stored to the accession that stored
    them. A row whose key was already counted from a different filing is a restatement (an amendment that repeats
    an original's rows) and adds nothing; rows repeated inside one filing all count. A date gets a point only when
    the filing reports an open-market row that day. Pure: the caller decides which filings are new.
    """
    seen: dict[str, str] = dict(known or {})
    per_day: dict[date, tuple[dict[str, Any], ProviderRef]] = {}
    for form in forms:
        open_days = {row.tx_date for row in form.rows if row.code in OPEN_CODES}
        by_day: dict[date, list[tuple[str, OpenRow]]] = {}
        for row in form.rows:
            key = row_key(form, row)
            if seen.get(key, form.accession) == form.accession:
                by_day.setdefault(row.tx_date, []).append((key, row))
        for day in sorted(open_days & by_day.keys()):
            pairs = by_day[day]
            for key, _ in pairs:
                seen[key] = form.accession
            fragment = _day_meta(form, [row for _, row in pairs], [key for key, _ in pairs])
            if day in per_day:
                meta, source = per_day[day]
                per_day[day] = (_merge_meta(meta, fragment), source)
            else:
                source = ProviderRef(provider=PROVIDER, url=form.url, fetched_at=form.fetched_at)
                per_day[day] = (fragment, source)
    return [_point(symbol, day, meta, source) for day, (meta, source) in sorted(per_day.items())]


def merge_point(existing: IndicatorPoint | None, incoming: IndicatorPoint) -> IndicatorPoint:
    """Combine a day's totals with what the store already holds for that day.

    The caller builds ``incoming`` with ``aggregate_points(..., known=...)``, so its rows are not already stored and
    the totals add. The first stored source is kept.
    """
    if existing is None:
        return incoming
    meta = _merge_meta(existing.meta, incoming.meta)
    return existing.model_copy(
        update={"value": float(meta["buy_shares"]) - float(meta["sell_shares"]), "meta": meta}
    )


def insider_summary(
    points: Sequence[IndicatorPoint],
    *,
    days: int = DEFAULT_SUMMARY_DAYS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Symbol-card summary of ``insider.tx`` points inside the last ``days`` days.

    ``buyers`` and ``sellers`` are counts of distinct reporting-owner names; ``transactions`` counts open-market
    rows (P and S). ``net_shares`` is 0 and ``transactions`` 0 when the window is empty; value fields are None
    when no priced transaction exists.
    """
    reference = now or datetime.now(UTC)
    cutoff = reference - timedelta(days=days)
    window = [p for p in points if cutoff <= ensure_utc(p.ts) <= reference]
    buyers: list[str] = []
    sellers: list[str] = []
    buy_value: float | None = None
    sell_value: float | None = None
    transactions = 0
    for point in window:
        meta = point.meta
        buyers = _unique([*buyers, *meta.get("buyers", [])])
        sellers = _unique([*sellers, *meta.get("sellers", [])])
        buy_value = _add_optional(buy_value, meta.get("buy_value_usd"))
        sell_value = _add_optional(sell_value, meta.get("sell_value_usd"))
        transactions += int(meta.get("buy_count", 0)) + int(meta.get("sell_count", 0))
    last = max((ensure_utc(p.ts) for p in window), default=None)
    return {
        "net_shares": float(sum(p.value for p in window)),
        "buy_value_usd": buy_value,
        "sell_value_usd": sell_value,
        "buyers": len(buyers),
        "sellers": len(sellers),
        "transactions": transactions,
        "last_date": last.date().isoformat() if last else None,
    }


# ── scope ──────────────────────────────────────────────────────────────────


def _normalise(symbol: str) -> str:
    return symbol.strip().upper().replace(".", "-")


def _market_cap(event: CorpEvent) -> float:
    value = event.fields.get("market_cap")
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    return float(value)


def scope_symbols(
    *,
    watchlist: Iterable[str],
    earnings: Iterable[CorpEvent],
    issuers: dict[str, SecIssuer],
) -> list[str]:
    """Equity symbols with a SEC CIK: the watchlist, then large caps with earnings near today.

    See :func:`scope_plan` for the share-class collapse.
    """
    symbols, _ = scope_plan(watchlist=watchlist, earnings=earnings, issuers=issuers)
    return symbols


def scope_plan(
    *,
    watchlist: Iterable[str],
    earnings: Iterable[CorpEvent],
    issuers: dict[str, SecIssuer],
) -> tuple[list[str], list[tuple[str, str]]]:
    """Scope symbols, plus the collapses made for them.

    Symbols that share a CIK (share classes such as GOOG and GOOGL) are collapsed to the first one in scope, because
    a filing history is per company. The result is ``(symbols, collapses)`` where each collapse is
    ``(dropped_symbol, kept_symbol)``. The kept symbol's Form 4 rows cover every class of the issuer, so the
    collector reports each collapse rather than dropping the symbol silently.
    """
    ordered: list[str] = []
    for raw in watchlist:
        symbol = _normalise(raw)
        if symbol and symbol not in ordered:
            ordered.append(symbol)
    large = sorted(
        {
            _normalise(event.symbol)
            for event in earnings
            if event.symbol and _market_cap(event) >= MARKET_CAP_MIN_USD
        }
    )
    for symbol in large:
        if symbol not in ordered:
            ordered.append(symbol)
    out: list[str] = []
    kept_by_cik: dict[int, str] = {}
    collapses: list[tuple[str, str]] = []
    for symbol in ordered:
        issuer = issuers.get(symbol)
        if issuer is None:
            continue
        kept = kept_by_cik.get(issuer.cik)
        if kept is not None:
            collapses.append((symbol, kept))
            continue
        kept_by_cik[issuer.cik] = symbol
        out.append(symbol)
    return out, collapses


def _known_accessions(points: Iterable[IndicatorPoint]) -> set[str]:
    known: set[str] = set()
    for point in points:
        for accession in point.meta.get("filings", []):
            if isinstance(accession, str):
                known.add(accession)
    return known


def _known_tx_keys(points: Iterable[IndicatorPoint]) -> dict[str, str]:
    """Row key -> accession that stored it, across stored points."""
    known: dict[str, str] = {}
    for point in points:
        for entry in point.meta.get("tx_keys", []):
            if (
                isinstance(entry, dict)
                and isinstance(entry.get("key"), str)
                and isinstance(entry.get("accession"), str)
            ):
                known[entry["key"]] = entry["accession"]
    return known


# ── collector ──────────────────────────────────────────────────────────────


class InsiderForm4Collector:
    """Net open-market insider transactions from SEC Form 4 filings (keyless, honest SEC client)."""

    name = COLLECTOR_NAME
    after: tuple[str, ...] = (SEC_TICKERS_COLLECTOR,)
    interval_s = INTERVAL_S
    lock_group: str | None = None

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        now = ctx.now()
        issuers = ticker_to_issuer(load_issuers(ctx.settings.ref_dir))
        if not issuers:
            raise FetchError(COLLECTOR_NAME, None, "SEC ticker reference missing; run ref.sec_tickers first")
        earnings_start = now.date() - timedelta(days=EARNINGS_WINDOW_DAYS)
        earnings_end = now.date() + timedelta(days=EARNINGS_WINDOW_DAYS)
        scope, collapses = scope_plan(
            watchlist=ctx.store.get_watchlist(),
            earnings=ctx.store.query_corp(earnings_start, earnings_end, types=("earnings",)),
            issuers=issuers,
        )
        notes: list[str] = []
        for dropped, kept in collapses:
            ctx.store.kv_set(f"{ALIAS_KEY_PREFIX}{dropped}", kept)
            notes.append(
                f"{dropped} shares CIK {issuers[kept].cik} with {kept}: its Form 4 rows are recorded under {kept} "
                f"for every share class; {dropped} has no separate insider.tx indicator"
            )
        if not scope:
            return CollectorResult(items=0, notes=["no equity symbols with a SEC CIK in scope"])

        cursor_raw = ctx.store.kv_get(CURSOR_KEY)
        start = (
            cursor_raw % len(scope) if isinstance(cursor_raw, int) and not isinstance(cursor_raw, bool) else 0
        )
        batch = [
            scope[(start + offset) % len(scope)] for offset in range(min(MAX_COMPANIES_PER_RUN, len(scope)))
        ]
        ctx.store.kv_set(CURSOR_KEY, (start + len(batch)) % len(scope))

        stored = 0
        failures: list[FetchError] = []
        for symbol in batch:
            try:
                count, company_notes = await self._process_company(ctx, symbol, issuers[symbol], now)
            except FetchError as exc:
                failures.append(exc)
                notes.append(f"{symbol}: {exc}")
                log.warning("sent.insider_form4 %s failed: %s", symbol, exc)
                continue
            stored += count
            notes.extend(company_notes)
        if failures and len(failures) == len(batch):
            raise failures[-1]
        return CollectorResult(items=stored, notes=notes)

    async def _process_company(
        self,
        ctx: CollectorContext,
        symbol: str,
        issuer: SecIssuer,
        now: datetime,
    ) -> tuple[int, list[str]]:
        notes: list[str] = []
        submissions_url = SUBMISSIONS_URL.format(cik=issuer.cik)
        result = await ctx.http.get(submissions_url, profile="sec")
        try:
            rows = parse_submission_rows(result.content)
        except ValueError as exc:
            return 0, [f"{symbol}: submissions unreadable: {exc}"]

        indicator = f"{INDICATOR_PREFIX}{symbol}"
        cutoff = now - timedelta(days=LOOKBACK_DAYS + 30)
        existing_points = ctx.store.query_indicator(indicator, since=cutoff)
        known = _known_accessions(existing_points)
        known_keys = _known_tx_keys(existing_points)
        last_key = f"{LAST_KEY_PREFIX}{issuer.cik}"
        last_raw = ctx.store.kv_get(last_key)
        last_accession = last_raw if isinstance(last_raw, str) else None
        since = now.date() - timedelta(days=LOOKBACK_DAYS)
        pending = select_pending(rows, last_accession=last_accession, since=since)

        forms: list[Form4] = []
        cursor: str | None = None
        for row in pending:
            if row.accession in known:
                cursor = row.accession
                continue
            url = filing_url(issuer.cik, row.accession, row.primary)
            if url is None:
                notes.append(f"{symbol} {row.accession}: no primary document, skipped")
                cursor = row.accession
                continue
            try:
                raw = await ctx.http.get(url, profile="sec")
            except FetchError as exc:
                # Stop here: the cursor stays at the last filing that was handled, so the next run retries this one.
                notes.append(f"{symbol} {row.accession}: {exc}")
                break
            try:
                form = parse_form4(raw.content, accession=row.accession, url=url, fetched_at=raw.fetched_at)
            except ValueError as exc:
                notes.append(f"{symbol} {row.accession}: {exc}")
                cursor = row.accession
                continue
            cursor = row.accession
            if form.issuer_cik != issuer.cik:
                # The submissions list also holds filings where this company is the reporting owner (its
                # stakes in other issuers). Those are not this company's insider trades.
                continue
            forms.append(form)

        contributed = 0
        if forms:
            new_points = aggregate_points(symbol, forms, known=known_keys)
            existing_by_ts = {p.ts: p for p in existing_points}
            ctx.store.upsert_indicator_points([merge_point(existing_by_ts.get(p.ts), p) for p in new_points])
            contributed = len(_known_accessions(new_points))
        if cursor is not None:
            ctx.store.kv_set(last_key, cursor)
        return contributed, notes
