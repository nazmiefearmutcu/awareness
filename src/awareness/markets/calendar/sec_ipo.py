"""IPO pipeline from the SEC EDGAR daily form index (v2, keyless primary source).

The IPO calendar cannot come from Nasdaq while it refuses this client, so the pipeline stages are read
from the EDGAR daily index (``daily-index/<YYYY>/QTR<q>/form.<YYYYMMDD>.idx``). One deal per issuer CIK:

* ``filed``: ``S-1`` / ``F-1`` (first registration). Amendments ``S-1/A`` / ``F-1/A`` keep the latest amendment
  date in ``fields.amended_at``. An amendment with no tracked registration opens NO deal: its date is an
  amendment date, not a filing date, and the original registration predates the processed window.
* ``priced``: ``424B4`` or ``424B1`` for a CIK whose S-1/F-1 was filed in the last 365 days. Other 424B
  forms, and 424B1/424B4 with no tracked registration, are not IPO pricing and are skipped.
* ``withdrawn``: ``RW`` for a CIK whose deal is still ``filed``. ``RW WD`` is a different form and is ignored.
* ``closed``: a pending deal that is superseded by a new registration more than 365 days after its first
  filing (``closed_reason="superseded"``) or that was never priced within 365 days (``"stale"``). Closed
  deals are emitted with status ``unconfirmed`` so the calendar does not show them as live.

Exclusions: names containing ``Trust``, ``Fund`` or ``ETF`` are dropped. SPACs (names ending in
``Acquisition Corp`` / ``Acquisition Corporation``) are kept with ``fields.spac=True``. Issuers present in the
SEC ticker reference are flagged ``fields.listed_issuer=True`` (filed-stage ones are hidden by default by the API).

The parsers and the stage rules are pure. The collector walks the business days from the last processed day
(kv ``sec_ipo.last_day``), capped per run, and keeps each deal's state in kv ``sec_ipo.deal:<cik>``.

Weekends and US federal holidays (and their observed days) are skipped without a request. A weekday answered
403/404 is a refusal or a moved endpoint, not a holiday: the cursor moves over it only when a later day in the
same run answers 2xx, and a run with no 2xx at all raises so the provider is recorded as failing. Refusals
are counted by the HTTP HostGuard under the ``sec-daily-index`` scope.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from typing import Any

from awareness.markets.calendar.corp_merge import upsert_merged
from awareness.markets.calendar.corporate import corp_event_id
from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.http import FetchError, HostCoolingDown
from awareness.markets.models import CorpEvent, ProviderRef
from awareness.markets.ref.sec_tickers import COLLECTOR_NAME as SEC_TICKERS_COLLECTOR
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
MAX_DAYS_PER_RUN = 130  # > BACKFILL_DAYS: a fresh install (or a far-behind cursor) reaches today in one run, not ~18 h
PRICING_LOOKBACK_DAYS = 365
LAST_DAY_KEY = "sec_ipo.last_day"
# The SEC ticker fetch stamp the listed-issuer flags were last refreshed against (see refresh_listed_flags).
REF_STAMP_KEY = "corp.sec_ipo.ref_stamp"
DEAL_KEY_PREFIX = "sec_ipo.deal:"
NO_FILE_STATUSES = frozenset({403, 404})

REGISTRATION_FORMS = frozenset({"S-1", "F-1"})
AMENDMENT_FORMS = frozenset({"S-1/A", "F-1/A"})
PRICING_FORMS = frozenset({"424B4", "424B1"})
WITHDRAWAL_FORMS = frozenset({"RW"})
TRACKED_FORMS = REGISTRATION_FORMS | AMENDMENT_FORMS | PRICING_FORMS | WITHDRAWAL_FORMS

CLOSED_STAGE = "closed"
CLOSED_STATUS = "unconfirmed"  # a CorpEvent status: no pricing confirmed for a deal that is no longer live

# Within one day, registrations are applied before amendments, pricing and withdrawals.
_FORM_ORDER = {
    **dict.fromkeys(REGISTRATION_FORMS, 0),
    **dict.fromkeys(AMENDMENT_FORMS, 1),
    **dict.fromkeys(PRICING_FORMS, 2),
    **dict.fromkeys(WITHDRAWAL_FORMS, 3),
}

# Trusts, funds, ETFs and insurance-product registrants (annuity S-1s seen in the smoke run) are not IPO issuers.
_EXCLUDED_NAME_RE = re.compile(
    r"\b(Trust|Fund|ETF|Life Insurance|Insurance Company|Annuity|Annuities|Separate Account)\b", re.IGNORECASE
)
_SPAC_NAME_RE = re.compile(r"Acquisition Corp(oration)?\.?$", re.IGNORECASE)
# The form column is padded to a fixed width, so the form ends at the first gap of two or more spaces. A single
# space inside the form token (``RW WD``) is part of the form, so ``RW WD`` and ``RW  WD Partners`` differ.
# The header's "Company Name" offset is not used: real rows start the company further right than the header.
_FORM_GAP_RE = re.compile(r"^(\S+(?: \S+)?)\s{2,}(\S.*)$")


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
    closed_reason: str | None = None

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
            "closed_reason": self.closed_reason,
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
            closed_reason=str(raw["closed_reason"]) if raw.get("closed_reason") else None,
        )


def is_excluded_name(company: str) -> bool:
    """Trusts, funds, ETFs and insurance-product registrants (annuity S-1s) are not IPO issuers."""
    return bool(_EXCLUDED_NAME_RE.search(company))


def is_spac_name(company: str) -> bool:
    return bool(_SPAC_NAME_RE.search(company.strip()))


def daily_index_url(day: date) -> str:
    return DAILY_INDEX_URL.format(year=day.year, quarter=(day.month - 1) // 3 + 1, ymd=day.strftime("%Y%m%d"))


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    following = date(year + (month == 12), month % 12 + 1, 1)
    last = following - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


@lru_cache(maxsize=16)
def _holidays_of_year(year: int) -> frozenset[date]:
    """US federal holidays of one year, with weekend holidays observed on the adjacent weekday (EDGAR is closed)."""
    holidays = [
        date(year, 1, 1),  # New Year's Day
        _nth_weekday(year, 1, 0, 3),  # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),  # Presidents' Day
        _last_weekday(year, 5, 0),  # Memorial Day
        date(year, 6, 19),  # Juneteenth
        date(year, 7, 4),  # Independence Day
        _nth_weekday(year, 9, 0, 1),  # Labor Day
        _nth_weekday(year, 10, 0, 2),  # Columbus Day
        date(year, 11, 11),  # Veterans Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving
        date(year, 12, 25),  # Christmas Day
    ]
    observed: set[date] = set()
    for holiday in holidays:
        observed.add(holiday)
        if holiday.weekday() == 5:  # Saturday: the Friday before is observed
            observed.add(holiday - timedelta(days=1))
        elif holiday.weekday() == 6:  # Sunday: the Monday after is observed
            observed.add(holiday + timedelta(days=1))
    return frozenset(observed)


def is_sec_holiday(day: date) -> bool:
    """True when EDGAR publishes no daily index (federal holiday or its observed day). No request is sent."""
    return any(day in _holidays_of_year(year) for year in (day.year - 1, day.year, day.year + 1))


def _split_form_and_company(head: str) -> tuple[str, str] | None:
    """``"RW  WD Partners Inc"`` -> ``("RW", "WD Partners Inc")``; ``"RW WD     Acme"`` -> ``("RW WD", "Acme")``."""
    match = _FORM_GAP_RE.match(head)
    if match is None:
        return None
    return match.group(1), match.group(2).strip()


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
        head, cik_text, date_text, file_name = parts
        if not cik_text.isdigit():
            continue
        try:
            filed = datetime.strptime(date_text, "%Y%m%d").date()
        except ValueError:
            continue
        split = _split_form_and_company(head)
        if split is None:
            continue
        form, company = split
        if form not in TRACKED_FORMS or not company:
            continue
        rows.append(IndexRow(form=form, company=company, cik=int(cik_text), filed=filed, file_name=file_name))
    return rows


def _event_id(row: IndexRow) -> str:
    return corp_event_id("ipo", None, row.filed, f"cik:{row.cik}")


def _new_deal(row: IndexRow) -> Deal:
    return Deal(
        cik=row.cik,
        event_id=_event_id(row),
        company=row.company,
        first_filed=row.filed,
        stage="filed",
        stage_date=row.filed,
        form=row.form,
        filing_url=row.url,
        spac=is_spac_name(row.company),
    )


def _set_stage(deal: Deal, stage: str, row: IndexRow) -> Deal:
    deal.stage = stage
    deal.stage_date = row.filed
    deal.form = row.form
    deal.filing_url = row.url
    return deal


def _register(deals: dict[int, Deal], row: IndexRow, closed: list[Deal] | None) -> Deal | None:
    deal = deals.get(row.cik)
    if deal is not None and deal.event_id == _event_id(row):
        return None  # this registration is already applied
    if deal is not None and deal.stage == "filed":
        if (row.filed - deal.first_filed).days <= PRICING_LOOKBACK_DAYS:
            return None  # the same pending cycle: the first filing date stays
        # A pending deal older than the lookback can no longer be priced: close it, then start the new cycle.
        if closed is not None:
            closed.append(replace(deal, stage=CLOSED_STAGE, closed_reason="superseded"))
    new = _new_deal(row)
    deals[row.cik] = new
    return new


def _amend(deals: dict[int, Deal], row: IndexRow) -> Deal | None:
    """Amendments only update a tracked pending deal. An amendment with no tracked registration opens nothing."""
    deal = deals.get(row.cik)
    if (
        deal is None
        or deal.stage != "filed"
        or (deal.amended_at is not None and deal.amended_at >= row.filed)
    ):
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


def advance(deals: dict[int, Deal], row: IndexRow, closed: list[Deal] | None = None) -> Deal | None:
    """Apply one index row to the deal state. Returns the deal when its state changed, else ``None``.

    Deals superseded by this row are appended to ``closed`` (when given) so the caller can persist them.
    """
    if is_excluded_name(row.company):
        return None
    if row.form in REGISTRATION_FORMS:
        return _register(deals, row, closed)
    if row.form in AMENDMENT_FORMS:
        return _amend(deals, row)
    if row.form in PRICING_FORMS:
        return _price(deals, row)
    if row.form in WITHDRAWAL_FORMS:
        return _withdraw(deals, row)
    return None


def expire_stale(deals: dict[int, Deal], today: date) -> list[Deal]:
    """Close pending deals whose registration is older than the pricing lookback. Returns the closed deals."""
    closed: list[Deal] = []
    for deal in deals.values():
        if deal.stage == "filed" and (today - deal.first_filed).days > PRICING_LOOKBACK_DAYS:
            deal.stage = CLOSED_STAGE
            deal.closed_reason = "stale"
            closed.append(deal)
    return closed


def deal_event(deal: Deal, *, symbol: str | None, listed: bool, fetched_at: datetime) -> CorpEvent:
    """The corporate event for one deal's current stage. ``date`` is the stage date."""
    closed = deal.stage == CLOSED_STAGE
    return CorpEvent(
        id=deal.event_id,
        type="ipo",
        symbol=symbol,
        company=deal.company,
        date=deal.stage_date,
        status=CLOSED_STATUS if closed else deal.stage,  # type: ignore[arg-type]
        fields={
            "cik": deal.cik,
            "form": deal.form,
            "filing_url": deal.filing_url,
            "amended_at": deal.amended_at.isoformat() if deal.amended_at else None,
            "spac": deal.spac,
            "first_filed": deal.first_filed.isoformat(),
            "listed_issuer": listed,
            "closed_reason": deal.closed_reason,
        },
        sources=[ProviderRef(provider=PROVIDER, url=deal.filing_url, fetched_at=fetched_at, basis="native")],
        updated_at=fetched_at,
    )


def _write_event(store: MarketsStore, event: CorpEvent) -> None:
    """Merge-on-write, then pin the stage date and status on the stored row.

    ``upsert_merged`` keeps the stored (first-filed) date and never weakens a status, so the stage date and a
    closed status are applied by re-validating the merged row rather than by copying fields onto it.
    """
    upsert_merged(store, [event])
    stored = store.get_corp(event.id)
    if stored is None or (stored.date == event.date and stored.status == event.status):
        return
    final = CorpEvent.model_validate({**stored.model_dump(), "date": event.date, "status": event.status})
    store.upsert_corp_events([final])


def persist_deal(store: MarketsStore, deal: Deal, *, issuer: SecIssuer | None, fetched_at: datetime) -> None:
    """Write the deal's event (same id = same deal) and save its kv state.

    An issuer present in the SEC ticker reference is flagged ``listed_issuer``: a filed-stage registration from an
    already-listed company is usually a follow-on or resale, and the API hides those by default; a deal that has
    priced stays visible (a fresh IPO enters the ticker reference once it lists).
    """
    event = deal_event(
        deal,
        symbol=issuer.ticker if issuer is not None else None,
        listed=issuer is not None,
        fetched_at=fetched_at,
    )
    _write_event(store, event)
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


def _sec_fetched_at(stored: CorpEvent, stage_date: date) -> datetime:
    """The stored row's own SEC fetch time, so a reference refresh does not make the row look newly fetched."""
    for src in stored.sources:
        if src.provider == PROVIDER:
            return src.fetched_at
    if stored.updated_at is not None:
        return stored.updated_at
    return datetime.combine(stage_date, time.min, tzinfo=UTC)


def refresh_listed_flags(
    store: MarketsStore, deals: Mapping[int, Deal], issuers: Mapping[int, SecIssuer]
) -> int:
    """Re-flag stored deals after the SEC ticker list changed. Returns the number of rows rewritten.

    ``upsert_merged`` overwrites ``listed_issuer`` every time but keeps a stored ``symbol`` (it is only ever
    filled in, never cleared or replaced). So a row needs a rewrite only when the flag differs or when a symbol
    can be added; comparing the symbol as well would rewrite a delisted issuer's row on every call.
    """
    rewritten = 0
    for deal in deals.values():
        stored = store.get_corp(deal.event_id)
        if stored is None:
            continue
        issuer = issuers.get(deal.cik)
        listed = issuer is not None
        if bool(stored.fields.get("listed_issuer")) == listed and not (stored.symbol is None and issuer is not None):
            continue
        persist_deal(store, deal, issuer=issuer, fetched_at=_sec_fetched_at(stored, deal.stage_date))
        rewritten += 1
    return rewritten


def _ordered(rows: Iterable[IndexRow]) -> list[IndexRow]:
    return sorted(rows, key=lambda r: _FORM_ORDER.get(r.form, 9))


def _day_window(start: date, today: date, max_days: int) -> list[date]:
    if start > today:
        return []
    end = min(today, start + timedelta(days=max_days - 1))
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def _resolved_through(window: list[date], outcomes: Mapping[date, str]) -> date | None:
    """The last day up to which every day is settled, so the kv cursor may move there.

    A day is settled when it was skipped (weekend/holiday), answered 2xx, or answered 403/404 while a later day
    in the same run answered 2xx (the EDGAR index is published on every business day, so the refusal before a
    2xx is not a file that will appear later). A 403/404 after the last 2xx stays unsettled and is retried.
    """
    last_ok = max((day for day, outcome in outcomes.items() if outcome == "ok"), default=None)
    resolved: date | None = None
    for day in window:
        outcome = outcomes.get(day)
        if outcome is None:  # not reached: an error or today's index is not published yet
            break
        if outcome == "nofile" and (last_ok is None or day > last_ok):
            break
        resolved = day
    return resolved


def _last_done(store: MarketsStore) -> date | None:
    raw = store.kv_get(LAST_DAY_KEY)
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw))
    except ValueError:
        return None


def _apply_day(
    store: MarketsStore,
    deals: dict[int, Deal],
    issuers: Mapping[int, SecIssuer],
    rows: Iterable[IndexRow],
    fetched_at: datetime,
) -> tuple[int, int]:
    """Apply one day's rows and persist each changed deal. Returns (events written, pricing rows skipped)."""
    changed: dict[int, Deal] = {}
    closed: list[Deal] = []
    skipped = 0
    for row in _ordered(rows):
        if row.form in PRICING_FORMS and row.cik not in deals and not is_excluded_name(row.company):
            skipped += 1
        deal = advance(deals, row, closed)
        if deal is not None:
            changed[deal.cik] = deal
    for old in closed:  # before the new deal of the same CIK, so the kv state ends on the current deal
        persist_deal(store, old, issuer=issuers.get(old.cik), fetched_at=fetched_at)
    for deal in changed.values():
        persist_deal(store, deal, issuer=issuers.get(deal.cik), fetched_at=fetched_at)
    return len(changed) + len(closed), skipped


@dataclass
class _Walk:
    """What one pass over the window's daily indexes did."""

    outcomes: dict[date, str] = field(
        default_factory=dict
    )  # per requested day: "ok" (2xx) or "nofile" (403/404)
    written: int = 0
    skipped_pricing: int = 0
    late_entries: int = 0
    days_with_index: int = 0
    refused_days: int = 0
    refused_url: str = ""
    refused_status: int | None = None
    error: FetchError | None = None
    notes: list[str] = field(default_factory=list)


async def _walk_window(
    ctx: CollectorContext,
    window: list[date],
    today: date,
    deals: dict[int, Deal],
    issuers: Mapping[int, SecIssuer],
) -> _Walk:
    """Fetch and apply each business day of the window. Weekends and holidays are skipped without a request."""
    walk = _Walk()
    for day in window:
        if day.weekday() >= 5 or is_sec_holiday(day):
            walk.outcomes[day] = "skip"  # no index is published: no request, no refusal
            continue
        try:
            result = await ctx.http.get(daily_index_url(day), profile="sec", guard_scope=GUARD_SCOPE)
        except FetchError as exc:
            if isinstance(exc, HostCoolingDown) or exc.status not in NO_FILE_STATUSES:
                walk.error = exc
                walk.notes.append(f"sec_ipo: {day.isoformat()} index failed: {exc}")
                break
            if day == today:
                break  # not published yet; retried on the next run
            walk.outcomes[day] = "nofile"
            walk.refused_days += 1
            walk.refused_url, walk.refused_status = exc.url, exc.status
            continue
        walk.outcomes[day] = "ok"
        walk.days_with_index += 1
        rows = parse_daily_index(result.text)
        current = [row for row in rows if (day - row.filed).days <= PRICING_LOOKBACK_DAYS]
        walk.late_entries += len(rows) - len(
            current
        )  # old filings re-listed in a later index: not new events
        n, skipped = _apply_day(ctx.store, deals, issuers, current, result.fetched_at)
        walk.written += n
        walk.skipped_pricing += skipped
    return walk


class SecIpoCollector:
    """SEC daily-index IPO pipeline: filed -> priced / withdrawn / closed, one event per deal."""

    name = COLLECTOR_NAME
    after: tuple[str, ...] = (SEC_TICKERS_COLLECTOR,)
    interval_s = INTERVAL_S
    lock_group: str | None = "corp"

    def __init__(
        self, *, backfill_days: int = BACKFILL_DAYS, max_days_per_run: int = MAX_DAYS_PER_RUN
    ) -> None:
        self.backfill_days = backfill_days
        self.max_days_per_run = max_days_per_run

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        now = ctx.now()
        today = now.astimezone(UTC).date()
        store = ctx.store
        last_done = _last_done(store)
        start = last_done + timedelta(days=1) if last_done else today - timedelta(days=self.backfill_days)
        window = _day_window(start, today, self.max_days_per_run)
        deals = load_deals(store)
        issuers = cik_to_issuer(load_issuers(ctx.settings.ref_dir))
        notes: list[str] = []
        # Local work, done before the index walk so that a refused or unreachable SEC index cannot hold it back.
        stamp = store.kv_get("ref.sec_tickers.fetched_at")
        if issuers and isinstance(stamp, str) and store.kv_get(REF_STAMP_KEY) != stamp:
            try:
                refreshed = refresh_listed_flags(store, deals, issuers)
            except Exception as exc:
                # The stamp stays unset, so the next run retries; a failed refresh must not block the walk.
                log.warning("sec_ipo: listed-issuer refresh failed: %s", exc)
                notes.append(f"listed-issuer refresh failed, retried next run: {type(exc).__name__}: {exc}")
            else:
                store.kv_set(REF_STAMP_KEY, stamp)
                if refreshed > 0:
                    log.info("sec_ipo: listed-issuer flags refreshed on %d deals", refreshed)
                    notes.append(f"listed-issuer flags refreshed on {refreshed} deals (new SEC ticker list)")
        walk = await _walk_window(ctx, window, today, deals, issuers)
        notes.extend(walk.notes)

        resolved = _resolved_through(window, walk.outcomes)
        if resolved is not None:
            store.kv_set(LAST_DAY_KEY, resolved.isoformat())
        if walk.error is not None and walk.days_with_index == 0:
            raise walk.error  # nothing was reachable this run: the scheduler records the provider as failing
        if walk.days_with_index == 0 and walk.refused_days:
            # Only 403/404 answers and no 2xx in the whole window: a refused or moved endpoint, not holidays.
            raise FetchError(
                walk.refused_url,
                walk.refused_status,
                f"no daily index answered 2xx in {walk.refused_days} requested weekdays",
            )
        stale = expire_stale(deals, today)
        for deal in stale:
            persist_deal(store, deal, issuer=issuers.get(deal.cik), fetched_at=now)
        written = walk.written + len(stale)
        if stale:
            notes.append(
                f"sec_ipo: {len(stale)} pending deals older than {PRICING_LOOKBACK_DAYS} days closed"
            )
        if walk.late_entries:
            notes.append(
                f"sec_ipo: {walk.late_entries} index rows dated more than {PRICING_LOOKBACK_DAYS} days before "
                "their index day were ignored"
            )
        if walk.skipped_pricing:
            notes.append(
                f"sec_ipo: {walk.skipped_pricing} 424B1/424B4 without a tracked S-1/F-1 were skipped"
            )
        if resolved is not None:
            notes.append(f"sec_ipo: indexed through {resolved.isoformat()}")
        return CollectorResult(items=written, notes=notes)


__all__ = [
    "Deal",
    "IndexRow",
    "SecIpoCollector",
    "advance",
    "daily_index_url",
    "deal_event",
    "expire_stale",
    "is_excluded_name",
    "is_spac_name",
    "load_deals",
    "parse_daily_index",
    "persist_deal",
]
