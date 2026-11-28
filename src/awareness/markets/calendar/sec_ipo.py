"""IPO pipeline from the SEC EDGAR daily form index (v2, keyless primary source).

The IPO calendar cannot come from Nasdaq while it refuses this client, so the pipeline stages are read
from the EDGAR daily index (``daily-index/<YYYY>/QTR<q>/form.<YYYYMMDD>.idx``). One deal per issuer CIK:

* ``filed``: ``S-1`` / ``F-1`` (first registration). Amendments ``S-1/A`` / ``F-1/A`` keep the latest amendment
  date in ``fields.amended_at``. An amendment with no tracked original filing opens the deal with the
  amendment's date and ``fields.original_filing_seen=False`` (the original predates the processed window).
* ``priced``: ``424B4`` or ``424B1`` for a CIK whose S-1/F-1 was filed in the last 365 days. Other 424B
  forms, and 424B1/424B4 with no tracked registration, are not IPO pricing and are skipped.
* ``withdrawn``: ``RW`` for a CIK whose deal is still ``filed``. ``RW WD`` is a different form and is ignored.

Exclusions: names containing ``Trust``, ``Fund`` or ``ETF`` are dropped. SPACs (names ending in
``Acquisition Corp`` / ``Acquisition Corporation``) are kept with ``fields.spac=True``.

The parsers and the stage rules are pure. The collector walks the business days from the last processed day
(kv ``sec_ipo.last_day``), capped per run, and keeps each deal's state in kv ``sec_ipo.deal:<cik>``.
A day with no index file (HTTP 403/404: weekends and holidays are not published) is not a failure.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from awareness.markets.calendar.corp_merge import merge_corp_event
from awareness.markets.calendar.corporate import corp_event_id
from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.http import FetchError, HostCoolingDown
from awareness.markets.models import CorpEvent, ProviderRef
from awareness.markets.ref.sec_tickers import SecIssuer, cik_to_issuer, load_issuers
from awareness.markets.store import MarketsStore

log = logging.getLogger(__name__)

PROVIDER = "sec"
COLLECTOR_NAME = "corp.sec_ipo"
DAILY_INDEX_URL = "https://www.sec.gov/Archives/edgar/daily-index/{year}/QTR{quarter}/form.{ymd}.idx"
ARCHIVES_URL = "https://www.sec.gov/Archives/"
GUARD_SCOPE = "sec-daily-index"
INTERVAL_S = 6 * 3600
BACKFILL_DAYS = 120
MAX_DAYS_PER_RUN = 30
PRICING_LOOKBACK_DAYS = 365
LAST_DAY_KEY = "sec_ipo.last_day"
DEAL_KEY_PREFIX = "sec_ipo.deal:"
NO_FILE_STATUSES = frozenset({403, 404})

REGISTRATION_FORMS = frozenset({"S-1", "F-1"})
AMENDMENT_FORMS = frozenset({"S-1/A", "F-1/A"})
PRICING_FORMS = frozenset({"424B4", "424B1"})
WITHDRAWAL_FORMS = frozenset({"RW"})
TRACKED_FORMS = REGISTRATION_FORMS | AMENDMENT_FORMS | PRICING_FORMS | WITHDRAWAL_FORMS

# Within one day, registrations are applied before amendments, pricing and withdrawals.
_FORM_ORDER = {
    **dict.fromkeys(REGISTRATION_FORMS, 0),
    **dict.fromkeys(AMENDMENT_FORMS, 1),
    **dict.fromkeys(PRICING_FORMS, 2),
    **dict.fromkeys(WITHDRAWAL_FORMS, 3),
}

_EXCLUDED_NAME_RE = re.compile(r"\b(Trust|Fund|ETF)\b", re.IGNORECASE)
_SPAC_NAME_RE = re.compile(r"Acquisition Corp(oration)?\.?$", re.IGNORECASE)
_RW_WD_RE = re.compile(r"RW\s+WD\s")  # "RW WD" is a withdrawal-of-request form, not a registration withdrawal


@dataclass(frozen=True)
class IndexRow:
    """One tracked row of a daily form index."""

    form: str
    company: str
    cik: int
    filed: date
    file_name: str

    @property
    def url(self) -> str:
        return ARCHIVES_URL + self.file_name


@dataclass
class Deal:
    """Pipeline state of one IPO, keyed by CIK in kv ``sec_ipo.deal:<cik>``."""

    cik: int
    event_id: str
    company: str
    first_filed: date
    stage: str
    stage_date: date
    form: str
    filing_url: str
    amended_at: date | None = None
    spac: bool = False
    original_filing_seen: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "cik": self.cik,
            "event_id": self.event_id,
            "company": self.company,
            "first_filed": self.first_filed.isoformat(),
            "stage": self.stage,
            "stage_date": self.stage_date.isoformat(),
            "form": self.form,
            "filing_url": self.filing_url,
            "amended_at": self.amended_at.isoformat() if self.amended_at else None,
            "spac": self.spac,
            "original_filing_seen": self.original_filing_seen,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Deal:
        return cls(
            cik=int(raw["cik"]),
            event_id=str(raw["event_id"]),
            company=str(raw["company"]),
            first_filed=date.fromisoformat(str(raw["first_filed"])),
            stage=str(raw["stage"]),
            stage_date=date.fromisoformat(str(raw["stage_date"])),
            form=str(raw["form"]),
            filing_url=str(raw["filing_url"]),
            amended_at=date.fromisoformat(str(raw["amended_at"])) if raw.get("amended_at") else None,
            spac=bool(raw.get("spac")),
            original_filing_seen=bool(raw.get("original_filing_seen", True)),
        )


def is_excluded_name(company: str) -> bool:
    """Trusts, funds and ETFs are not operating issuers."""
    return bool(_EXCLUDED_NAME_RE.search(company))


def is_spac_name(company: str) -> bool:
    return bool(_SPAC_NAME_RE.search(company.strip()))


def daily_index_url(day: date) -> str:
    return DAILY_INDEX_URL.format(year=day.year, quarter=(day.month - 1) // 3 + 1, ymd=day.strftime("%Y%m%d"))


def _split_form_and_company(rest: str) -> tuple[str, str] | None:
    """``"RW            Acme Corp"`` -> ``("RW", "Acme Corp")``. ``RW WD`` (a different form) gives ``None``."""
    if _RW_WD_RE.match(rest):
        return None
    tokens = rest.split(None, 1)
    if len(tokens) < 2:
        return None
    return tokens[0], tokens[1].strip()


def parse_daily_index(text: str) -> list[IndexRow]:
    """Tracked rows of one daily form index, in file order.

    The file is fixed-width with a header block and a dashed rule. Company names may contain spaces, so each
    row is split from the right: file name, filing date, CIK, and the remainder is ``form + company``.
    Malformed lines are skipped.
    """
    rows: list[IndexRow] = []
    in_body = False
    for raw in text.splitlines():
        line = raw.rstrip()
        if not in_body:
            in_body = line.startswith("---")
            continue
        if not line.strip():
            continue
        parts = line.rsplit(None, 3)
        if len(parts) != 4:
            continue
        rest, cik_text, date_text, file_name = parts
        if not cik_text.isdigit():
            continue
        try:
            filed = datetime.strptime(date_text, "%Y%m%d").date()
        except ValueError:
            continue
        split = _split_form_and_company(rest)
        if split is None:
            continue
        form, company = split
        if form not in TRACKED_FORMS or not company:
            continue
        rows.append(IndexRow(form=form, company=company, cik=int(cik_text), filed=filed, file_name=file_name))
    return rows


def _new_deal(row: IndexRow, *, original_seen: bool, amended_at: date | None = None) -> Deal:
    return Deal(
        cik=row.cik,
        event_id=corp_event_id("ipo", None, row.filed, f"cik:{row.cik}"),
        company=row.company,
        first_filed=row.filed,
        stage="filed",
        stage_date=row.filed,
        form=row.form,
        filing_url=row.url,
        amended_at=amended_at,
        spac=is_spac_name(row.company),
        original_filing_seen=original_seen,
    )


def _set_stage(deal: Deal, stage: str, row: IndexRow) -> Deal:
    deal.stage = stage
    deal.stage_date = row.filed
    deal.form = row.form
    deal.filing_url = row.url
    return deal


def _register(deals: dict[int, Deal], row: IndexRow) -> Deal | None:
    deal = deals.get(row.cik)
    event_id = corp_event_id("ipo", None, row.filed, f"cik:{row.cik}")
    if deal is not None and (deal.stage == "filed" or deal.event_id == event_id):
        return None  # the same pending deal (or this registration already applied); the first date stays
    new = _new_deal(row, original_seen=True)
    deals[row.cik] = new
    return new


def _amend(deals: dict[int, Deal], row: IndexRow) -> Deal | None:
    deal = deals.get(row.cik)
    if deal is None:
        new = _new_deal(row, original_seen=False, amended_at=row.filed)
        deals[row.cik] = new
        return new
    if deal.stage != "filed" or (deal.amended_at is not None and deal.amended_at >= row.filed):
        return None
    deal.amended_at = row.filed
    return deal


def _price(deals: dict[int, Deal], row: IndexRow) -> Deal | None:
    deal = deals.get(row.cik)
    if deal is None or deal.stage != "filed":
        return None
    if not 0 <= (row.filed - deal.first_filed).days <= PRICING_LOOKBACK_DAYS:
        return None
    return _set_stage(deal, "priced", row)


def _withdraw(deals: dict[int, Deal], row: IndexRow) -> Deal | None:
    deal = deals.get(row.cik)
    if deal is None or deal.stage != "filed":
        return None
    return _set_stage(deal, "withdrawn", row)


def advance(deals: dict[int, Deal], row: IndexRow) -> Deal | None:
    """Apply one index row to the deal state. Returns the deal when its state changed, else ``None``."""
    if is_excluded_name(row.company):
        return None
    if row.form in REGISTRATION_FORMS:
        return _register(deals, row)
    if row.form in AMENDMENT_FORMS:
        return _amend(deals, row)
    if row.form in PRICING_FORMS:
        return _price(deals, row)
    if row.form in WITHDRAWAL_FORMS:
        return _withdraw(deals, row)
    return None


def deal_event(deal: Deal, *, symbol: str | None, fetched_at: datetime) -> CorpEvent:
    """The corporate event for one deal's current stage. ``date`` is the stage date."""
    return CorpEvent(
        id=deal.event_id,
        type="ipo",
        symbol=symbol,
        company=deal.company,
        date=deal.stage_date,
        status=deal.stage,  # type: ignore[arg-type]
        fields={
            "cik": deal.cik,
            "form": deal.form,
            "filing_url": deal.filing_url,
            "amended_at": deal.amended_at.isoformat() if deal.amended_at else None,
            "spac": deal.spac,
            "first_filed": deal.first_filed.isoformat(),
            "original_filing_seen": deal.original_filing_seen,
        },
        sources=[ProviderRef(provider=PROVIDER, url=deal.filing_url, fetched_at=fetched_at, basis="native")],
        updated_at=fetched_at,
    )


def persist_deal(store: MarketsStore, deal: Deal, *, symbol: str | None, fetched_at: datetime) -> None:
    """Merge the deal's event into the store (same id = same deal) and save its kv state.

    ``corp_merge.merge_corp_event`` applies the field, source and status rules, but the event keeps the stage
    date: ``upsert_merged`` would keep the first-filed date, and a calendar must show the pricing date.
    """
    event = deal_event(deal, symbol=symbol, fetched_at=fetched_at)
    merged = merge_corp_event(store.get_corp(event.id), event)
    store.upsert_corp_events([merged.model_copy(update={"date": event.date})])
    store.kv_set(f"{DEAL_KEY_PREFIX}{deal.cik}", deal.to_dict())


def load_deals(store: MarketsStore) -> dict[int, Deal]:
    deals: dict[int, Deal] = {}
    for key, raw in store.kv_prefix(DEAL_KEY_PREFIX).items():
        try:
            deal = Deal.from_dict(raw)
        except (KeyError, TypeError, ValueError):
            log.warning("sec_ipo: ignoring malformed %s", key)
            continue
        deals[deal.cik] = deal
    return deals


def _ordered(rows: Iterable[IndexRow]) -> list[IndexRow]:
    return sorted(rows, key=lambda r: _FORM_ORDER.get(r.form, 9))


def _day_window(start: date, today: date, max_days: int) -> list[date]:
    if start > today:
        return []
    end = min(today, start + timedelta(days=max_days - 1))
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def _last_done(store: MarketsStore) -> date | None:
    raw = store.kv_get(LAST_DAY_KEY)
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw))
    except ValueError:
        return None


def _symbol(issuers: Mapping[int, SecIssuer], cik: int) -> str | None:
    issuer = issuers.get(cik)
    return issuer.ticker if issuer is not None else None


def _apply_day(
    store: MarketsStore,
    deals: dict[int, Deal],
    issuers: Mapping[int, SecIssuer],
    rows: Iterable[IndexRow],
    fetched_at: datetime,
) -> tuple[int, int]:
    """Apply one day's rows and persist each changed deal. Returns (deals written, pricing rows skipped)."""
    changed: dict[int, Deal] = {}
    skipped = 0
    for row in _ordered(rows):
        if row.form in PRICING_FORMS and row.cik not in deals and not is_excluded_name(row.company):
            skipped += 1
        deal = advance(deals, row)
        if deal is not None:
            changed[deal.cik] = deal
    for deal in changed.values():
        persist_deal(store, deal, symbol=_symbol(issuers, deal.cik), fetched_at=fetched_at)
    return len(changed), skipped


class SecIpoCollector:
    """SEC daily-index IPO pipeline: filed -> priced / withdrawn, one event per deal."""

    name = COLLECTOR_NAME
    interval_s = INTERVAL_S
    lock_group: str | None = "corp"

    def __init__(
        self, *, backfill_days: int = BACKFILL_DAYS, max_days_per_run: int = MAX_DAYS_PER_RUN
    ) -> None:
        self.backfill_days = backfill_days
        self.max_days_per_run = max_days_per_run

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        today = ctx.now().astimezone(UTC).date()
        store = ctx.store
        last_done = _last_done(store)
        start = last_done + timedelta(days=1) if last_done else today - timedelta(days=self.backfill_days)
        window = _day_window(start, today, self.max_days_per_run)
        deals = load_deals(store)
        issuers = cik_to_issuer(load_issuers(ctx.settings.ref_dir))
        notes: list[str] = []
        written = skipped_pricing = days_with_index = 0
        cursor = last_done
        error: FetchError | None = None

        for day in window:
            if day.weekday() < 5:  # weekends are never published; no request
                try:
                    result = await ctx.http.get(daily_index_url(day), profile="sec", guard_scope=GUARD_SCOPE)
                except FetchError as exc:
                    if isinstance(exc, HostCoolingDown) or exc.status not in NO_FILE_STATUSES:
                        error = exc
                        notes.append(f"sec_ipo: {day.isoformat()} index failed: {exc}")
                        break
                    if day == today:
                        break  # not published yet; retried on the next run
                else:
                    days_with_index += 1
                    n, skipped = _apply_day(
                        store, deals, issuers, parse_daily_index(result.text), result.fetched_at
                    )
                    written += n
                    skipped_pricing += skipped
            cursor = day
            store.kv_set(LAST_DAY_KEY, day.isoformat())

        if error is not None and days_with_index == 0:
            raise error  # nothing was reachable this run: the scheduler records the provider as failing
        if skipped_pricing:
            notes.append(f"sec_ipo: {skipped_pricing} 424B1/424B4 without a tracked S-1/F-1 were skipped")
        if cursor is not None:
            notes.append(f"sec_ipo: indexed through {cursor.isoformat()}")
        return CollectorResult(items=written, notes=notes)


__all__ = [
    "Deal",
    "IndexRow",
    "SecIpoCollector",
    "advance",
    "daily_index_url",
    "deal_event",
    "is_excluded_name",
    "is_spac_name",
    "load_deals",
    "parse_daily_index",
    "persist_deal",
]
