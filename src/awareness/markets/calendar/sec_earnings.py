"""SEC-confirmed earnings: 8-K item 2.02 filings and reported diluted EPS (XBRL companyconcept).

The SEC is the authoritative "it happened, and when" source for US earnings. An 8-K with item 2.02
(Results of Operations) is filed when results are released, and its acceptance time gives the release
instant. The XBRL ``EarningsPerShareDiluted`` concept carries the reported quarterly EPS, which is
matched to the 8-K that announced it.

Every helper except :class:`SecEarningsCollector` is a pure function over decoded payloads, so the
parsing can be tested on recorded fixtures without any network access. Nothing is guessed: a filing
with no matching EPS row keeps no EPS fields, and a fiscal Q4 is derived only when the three quarters
of its fiscal year are present and contiguous.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from awareness.markets.calendar.corp_merge import upsert_merged
from awareness.markets.calendar.corporate import corp_event_id
from awareness.markets.calendar.sec_submissions import decode_items
from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.http import FetchError
from awareness.markets.models import CorpEvent, ProviderRef
from awareness.markets.ref.sec_tickers import SecIssuer, load_issuers, ticker_to_issuer

log = logging.getLogger(__name__)

PROVIDER = "sec"
COLLECTOR_NAME = "corp.sec_earnings"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
EPS_CONCEPT_URL = (
    "https://data.sec.gov/api/xbrl/companyconcept/CIK{cik:010d}/us-gaap/EarningsPerShareDiluted.json"
)
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/{document}"
EARNINGS_ITEM = "2.02"
EARNINGS_FORMS = frozenset({"8-K", "8-K/A"})
LOOKBACK_DAYS = 400
FILING_WINDOW_DAYS = 45  # an EPS row is matched when it is first filed 0..45 days after the 8-K
MAX_SYMBOLS_PER_RUN = 60
CURSOR_KEY = "sec_earnings.cursor"
SCOPE_LOOKBACK_DAYS = 10  # earnings events dated today-10 .. today also put a symbol in scope
NEW_YORK = ZoneInfo("America/New_York")
BMO_BEFORE = time(9, 30)
AMC_FROM = time(16, 0)
QUARTER_DAYS = (80, 105)  # inclusive duration of a three-month (fiscal quarter) period
FISCAL_YEAR_DAYS = (350, 380)
_QUARTER_LABELS = frozenset({"Q1", "Q2", "Q3", "Q4"})
OWN_FILING_MAX_DAYS = 120  # a 10-Q or 10-K is filed this soon after its period end


@dataclass(frozen=True)
class _Filing:
    filed: date
    accepted: datetime
    accession: str
    form: str
    document: str | None


def _column(recent: dict[str, Any], key: str) -> list[Any]:
    value = recent.get(key)
    return value if isinstance(value, list) else []


def _at(column: list[Any], index: int) -> Any:
    return column[index] if index < len(column) else None


def _utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _day(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def _reported_filings(submissions: dict[str, Any], *, since: date) -> list[_Filing]:
    """8-K and 8-K/A filings whose item list includes 2.02, filed on or after ``since``, oldest first.

    A filing without a parseable acceptance time is skipped: the release instant is part of the event.
    """
    filings = submissions.get("filings") if isinstance(submissions, dict) else None
    recent = filings.get("recent") if isinstance(filings, dict) else None
    if not isinstance(recent, dict):
        return []
    forms = _column(recent, "form")
    out: list[_Filing] = []
    seen: set[str] = set()
    for index, raw_form in enumerate(forms):
        if not isinstance(raw_form, str):
            continue
        form = raw_form.strip().upper()
        if form not in EARNINGS_FORMS:
            continue
        codes = {item["code"] for item in decode_items(_at(_column(recent, "items"), index))}
        if EARNINGS_ITEM not in codes:
            continue
        filed = _day(_at(_column(recent, "filingDate"), index))
        if filed is None or filed < since:
            continue
        accepted = _utc(_at(_column(recent, "acceptanceDateTime"), index))
        accession = _at(_column(recent, "accessionNumber"), index)
        if accepted is None or not isinstance(accession, str) or not accession or accession in seen:
            continue
        seen.add(accession)
        document = _at(_column(recent, "primaryDocument"), index)
        out.append(
            _Filing(
                filed=filed,
                accepted=accepted,
                accession=accession,
                form=form,
                document=document if isinstance(document, str) and document else None,
            )
        )
    out.sort(key=lambda f: (f.accepted, f.accession))
    return out


def reported_dates(submissions: dict, *, since: date) -> list[tuple[date, datetime, str]]:
    """``(filing date, acceptance UTC, accession)`` for every 8-K / 8-K/A with item 2.02 since ``since``."""
    return [(f.filed, f.accepted, f.accession) for f in _reported_filings(submissions, since=since)]


def _quarter_label(fiscal_year: int | None, period: str | None) -> str | None:
    if fiscal_year is None or period not in _QUARTER_LABELS:
        return None
    return f"{fiscal_year}{period}"


def _own_filing_labels(row: dict[str, Any]) -> tuple[int | None, str | None]:
    """The ``fy``/``fp`` labels of a row, only when the row's filing is the period's own filing.

    The concept also carries XBRL comparatives filed years later under the later year's labels, so a
    label is trusted only when the first filing came within ``OWN_FILING_MAX_DAYS`` of the period end.
    """
    lag = (row["filed"] - row["end"]).days
    if not 0 <= lag <= OWN_FILING_MAX_DAYS:
        return None, None
    fiscal_year = row["fy"] if isinstance(row["fy"], int) and not isinstance(row["fy"], bool) else None
    period = row["fp"].upper() if isinstance(row["fp"], str) else None
    return fiscal_year, period


def _eps_period_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Each reporting period once, from its first filing (the value reported when it was new).

    The concept repeats a period in every later filing that shows it as a comparative, so the earliest
    ``filed`` row is the one that carries the period's own ``fy``/``fp`` labels.
    """
    units = payload.get("units") if isinstance(payload, dict) else None
    rows = units.get("USD/shares") if isinstance(units, dict) else None
    if not isinstance(rows, list):
        return []
    first: dict[tuple[date, date], dict[str, Any]] = {}
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        start, end, filed = _day(raw.get("start")), _day(raw.get("end")), _day(raw.get("filed"))
        val = _number(raw.get("val"))
        if start is None or end is None or filed is None or val is None or end < start:
            continue
        key = (start, end)
        current = first.get(key)
        if current is None or (filed, str(raw.get("accn"))) < (current["filed"], current["accn"]):
            first[key] = {
                "start": start,
                "end": end,
                "filed": filed,
                "val": val,
                "accn": str(raw.get("accn") or ""),
                "fy": raw.get("fy"),
                "fp": raw.get("fp"),
            }
    return sorted(first.values(), key=lambda r: (r["end"], r["start"]))


def parse_eps_concept(payload: dict) -> list[dict]:
    """Normalised reported EPS per fiscal quarter, including a derived fiscal Q4.

    Each row: ``start``, ``end``, ``filed`` (dates), ``val`` (float), ``accn``, ``fiscal_period`` (e.g.
    ``"2026Q3"``, or None when the filing's labels are not a quarter), ``derived`` (bool). Only periods
    of about three months are quarters; year-to-date and annual rows are not returned as quarters.

    A fiscal Q4 is ``FY - Q1 - Q2 - Q3`` and is produced only when the fiscal year's three quarters
    exist, are contiguous from the fiscal-year start, and no Q4 row is reported directly.
    """
    periods = _eps_period_rows(payload)
    quarters: list[dict[str, Any]] = []
    for row in periods:
        length = (row["end"] - row["start"]).days + 1
        if QUARTER_DAYS[0] <= length <= QUARTER_DAYS[1]:
            quarters.append(
                {
                    "start": row["start"],
                    "end": row["end"],
                    "filed": row["filed"],
                    "val": row["val"],
                    "accn": row["accn"],
                    "fiscal_period": _quarter_label(*_own_filing_labels(row)),
                    "derived": False,
                }
            )
    out = list(quarters)
    for row in periods:
        length = (row["end"] - row["start"]).days + 1
        if not (FISCAL_YEAR_DAYS[0] <= length <= FISCAL_YEAR_DAYS[1]):
            continue
        inside = sorted(
            (q for q in quarters if q["start"] >= row["start"] and q["end"] <= row["end"]),
            key=lambda q: q["start"],
        )
        if len(inside) != 3 or inside[0]["start"] != row["start"]:
            continue
        contiguous = all(inside[i + 1]["start"] == inside[i]["end"] + timedelta(days=1) for i in range(2))
        q4_start = inside[2]["end"] + timedelta(days=1)
        q4_length = (row["end"] - q4_start).days + 1
        if not contiguous or not (QUARTER_DAYS[0] <= q4_length <= QUARTER_DAYS[1]):
            continue
        if any(q["end"] == row["end"] for q in quarters):
            continue  # a reported Q4 row exists; never replace it with a derived value
        fiscal_year, _ = _own_filing_labels(row)
        out.append(
            {
                "start": q4_start,
                "end": row["end"],
                "filed": row["filed"],
                "val": round(row["val"] - sum(q["val"] for q in inside), 4),
                "accn": row["accn"],
                "fiscal_period": f"{fiscal_year}Q4" if fiscal_year is not None else None,
                "derived": True,
            }
        )
    return sorted(out, key=lambda r: (r["end"], r["derived"]))


def _match_eps(filed: date, rows: Sequence[tuple[int, dict[str, Any]]]) -> int | None:
    """Index of the quarter an 8-K announces: first filed 0..45 days after it and ending before it, latest end wins."""
    candidates = [
        (index, r)
        for index, r in rows
        if filed <= r["filed"] <= filed + timedelta(days=FILING_WINDOW_DAYS) and r["end"] < filed
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda c: (c[1]["end"], not c[1]["derived"]))[0]


def time_of_day(accepted: datetime) -> str:
    """``bmo`` before 09:30 New York time, ``amc`` at or after 16:00, otherwise ``dmh``."""
    local = accepted.astimezone(NEW_YORK).time()
    if local < BMO_BEFORE:
        return "bmo"
    if local >= AMC_FROM:
        return "amc"
    return "dmh"


def _sec_url(cik: int, filing: _Filing) -> str:
    folder = ARCHIVE_URL.format(cik=cik, accession=filing.accession.replace("-", ""), document="")
    return folder + filing.document if filing.document else folder.rstrip("/") + "/"


def build_earnings_events(
    symbol: str,
    cik: int,
    submissions: dict,
    eps_rows: list[dict],
    *,
    fetched_at: datetime,
    since: date,
) -> list[CorpEvent]:
    """One ``earnings`` event (status ``reported``) per 8-K item 2.02 filing, with EPS when matched."""
    name = submissions.get("name") if isinstance(submissions, dict) else None
    company = name.strip() if isinstance(name, str) and name.strip() else symbol
    filings = _reported_filings(submissions, since=since)
    # One event per filing date. An 8-K and its amendment on the same day are one release: the kept
    # filing is the earliest acceptance, and the day's EPS match is attached to it whichever form carried it.
    kept: dict[date, _Filing] = {}
    for filing in filings:  # oldest acceptance first, so setdefault keeps the earliest
        kept.setdefault(filing.filed, filing)
    # A period's EPS row belongs to at most one release. An 8-K/A is an amendment of a release, not a second
    # release, so a day that carries an original 8-K is tried before any amendment-only day: a later 8-K/A can
    # never take the EPS of the original it amends. Among original releases the latest day is tried first, so a
    # preliminary release that is superseded by a later one gives up the period to that later release.
    originals = {f.filed for f in filings if f.form == "8-K"}
    order = sorted(kept, key=lambda day: (day not in originals, -day.toordinal()))
    matches: dict[date, dict[str, Any] | None] = {}
    used: set[int] = set()
    for filed in order:
        available = [(i, r) for i, r in enumerate(eps_rows) if i not in used]
        index = _match_eps(filed, available)
        if index is None:
            matches[filed] = None
        else:
            used.add(index)
            matches[filed] = eps_rows[index]
    events: dict[str, CorpEvent] = {}
    for filed in sorted(kept):
        filing = kept[filed]
        sec_url = _sec_url(cik, filing)
        fields: dict[str, Any] = {
            "sec_accession": filing.accession,
            "sec_url": sec_url,
            "reported_at": filing.accepted.isoformat(),
            "form": filing.form,
        }
        match = matches[filed]
        if match is not None:
            fields["eps_actual"] = match["val"]
            fields["fiscal_period"] = match["fiscal_period"]
            fields["period_end"] = match["end"].isoformat()
            fields["eps_actual_derived"] = match["derived"]
        event_id = corp_event_id("earnings", symbol, filing.filed)
        events[event_id] = CorpEvent(
            id=event_id,
            type="earnings",
            symbol=symbol,
            company=company,
            date=filing.filed,
            time_of_day=time_of_day(filing.accepted),
            datetime_utc=filing.accepted,
            status="reported",
            fields=fields,
            sources=[ProviderRef(provider=PROVIDER, url=sec_url, fetched_at=fetched_at, basis="native")],
        )
    return list(events.values())


def _in_scope(ctx: CollectorContext, issuers: dict[str, SecIssuer], today: date) -> list[str]:
    symbols: set[str] = set()
    for raw in ctx.store.get_watchlist():
        symbols.add(raw.strip().upper().replace(".", "-"))
    for event in ctx.store.query_corp(today - timedelta(days=SCOPE_LOOKBACK_DAYS), today, types=["earnings"]):
        if event.symbol:
            symbols.add(event.symbol.strip().upper())
    return sorted(s for s in symbols if s in issuers)


def _next_batch(store: Any, universe: list[str]) -> list[str]:
    """Up to :data:`MAX_SYMBOLS_PER_RUN` symbols, continuing from the stored cursor and wrapping around."""
    count = len(universe)
    raw = store.kv_get(CURSOR_KEY)
    start = raw % count if isinstance(raw, int) and not isinstance(raw, bool) and count else 0
    take = min(MAX_SYMBOLS_PER_RUN, count)
    batch = [universe[(start + i) % count] for i in range(take)]
    if count:
        store.kv_set(CURSOR_KEY, (start + take) % count)
    return batch


class SecEarningsCollector:
    name = "corp.sec_earnings"
    interval_s = 3 * 3600
    lock_group = "corp"

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        now = ctx.now()
        since = now.date() - timedelta(days=LOOKBACK_DAYS)
        issuers = ticker_to_issuer(load_issuers(ctx.settings.ref_dir))
        universe = _in_scope(ctx, issuers, now.date())
        if not universe:
            return CollectorResult(items=0, notes=["no SEC-listed symbols in scope"])
        batch = _next_batch(ctx.store, universe)
        notes: list[str] = []
        events: list[CorpEvent] = []
        failures: list[FetchError] = []
        for symbol in batch:
            issuer = issuers[symbol]
            submissions_url = SUBMISSIONS_URL.format(cik=issuer.cik)
            try:
                result = await ctx.http.get(submissions_url, profile="sec")
                submissions = json.loads(result.content)
            except (FetchError, ValueError) as exc:
                failure = exc if isinstance(exc, FetchError) else FetchError(submissions_url, None, str(exc))
                failures.append(failure)
                notes.append(f"{symbol}: SEC submissions unavailable: {exc}")
                continue
            eps_rows: list[dict] = []
            if _reported_filings(submissions if isinstance(submissions, dict) else {}, since=since):
                try:
                    concept = await ctx.http.get(EPS_CONCEPT_URL.format(cik=issuer.cik), profile="sec")
                    eps_rows = parse_eps_concept(json.loads(concept.content))
                except (FetchError, ValueError) as exc:
                    notes.append(f"{symbol}: EPS concept unavailable, reported events without EPS: {exc}")
            events.extend(
                build_earnings_events(
                    symbol,
                    issuer.cik,
                    submissions if isinstance(submissions, dict) else {},
                    eps_rows,
                    fetched_at=result.fetched_at,
                    since=since,
                )
            )
        if failures and len(failures) == len(batch):
            raise failures[-1]
        written = upsert_merged(ctx.store, events)
        return CollectorResult(items=written, notes=notes)


__all__ = [
    "SecEarningsCollector",
    "build_earnings_events",
    "parse_eps_concept",
    "reported_dates",
    "time_of_day",
]
