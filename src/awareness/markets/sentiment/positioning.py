"""Futures positioning and short-sale volume (spec v2 §7.2).

Two keyless collectors feed the positioning endpoint:

* :class:`CftcCotCollector` — weekly Commitments of Traders net positions per market from the CFTC
  Socrata datasets. Markets are declared in ``data/cot_markets.yaml``. Indicators:
  ``cot.<KEY>.net`` (primary group long minus short, contracts) and ``cot.<KEY>.net_pct_oi``
  (net divided by open interest, times 100).
* :class:`FinraShortVolumeCollector` — FINRA daily short sale volume files. Indicator
  ``finra.shvol:<SYMBOL>`` is ShortVolume / TotalVolume for a bounded universe per day.

Parsers are pure functions over decoded payloads; the network is touched only by the collectors.
Nothing is invented: a row with a missing or non-numeric field is skipped, not padded.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import httpx
import yaml

from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.http import FetchError, FetchResult, HostCoolingDown
from awareness.markets.models import IndicatorPoint, ProviderRef

# ── CFTC Commitments of Traders ───────────────────────────────────────────

COT_URL = "https://publicreporting.cftc.gov/resource/{dataset}.json"
COT_DATASETS: dict[str, str] = {"tff": "gpe5-46if", "disagg": "72hh-3qpy", "legacy": "6dca-aqww"}
COT_PROVIDER = "cftc"
COT_REPORT_TIME = time(20, 30, tzinfo=UTC)  # indicator ts = report date at 20:30 UTC
COT_BACKFILL_DAYS = 3 * 365  # first run per report type
COT_INCREMENTAL_DAYS = 56  # later runs: last 8 weeks
COT_BACKFILL_KEY = "cot.backfill:{report}"
COT_MARKETS_PATH = Path(__file__).resolve().parent.parent / "data" / "cot_markets.yaml"

# report -> trader group -> (long field, short field). Field names verified on live responses.
COT_GROUPS: dict[str, dict[str, tuple[str, str]]] = {
    "tff": {
        "lev_money": ("lev_money_positions_long", "lev_money_positions_short"),
        "asset_mgr": ("asset_mgr_positions_long", "asset_mgr_positions_short"),
        "dealer": ("dealer_positions_long_all", "dealer_positions_short_all"),
    },
    "disagg": {
        "m_money": ("m_money_positions_long_all", "m_money_positions_short_all"),
        "prod_merc": ("prod_merc_positions_long", "prod_merc_positions_short"),
    },
    "legacy": {
        "noncomm": ("noncomm_positions_long_all", "noncomm_positions_short_all"),
        "comm": ("comm_positions_long_all", "comm_positions_short_all"),
    },
}


@dataclass(frozen=True)
class CotMarket:
    key: str
    name: str
    report: str
    contract_market_code: str
    group: str


def load_cot_markets(path: Path = COT_MARKETS_PATH) -> dict[str, CotMarket]:
    """Markets from the YAML file, keyed by upper-case key. Validates report, group and code uniqueness."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    markets: dict[str, CotMarket] = {}
    codes: set[str] = set()
    for key, spec in (raw.get("markets") or {}).items():
        report = str(spec["report"])
        group = str(spec["group"])
        code = str(spec["contract_market_code"]).strip()
        if report not in COT_GROUPS:
            raise ValueError(f"cot market {key}: unknown report {report!r}")
        if group not in COT_GROUPS[report]:
            raise ValueError(f"cot market {key}: group {group!r} not in report {report!r}")
        if code in codes:
            raise ValueError(f"cot market {key}: duplicate contract_market_code {code}")
        codes.add(code)
        k = str(key).upper()
        markets[k] = CotMarket(
            key=k, name=str(spec["name"]), report=report, contract_market_code=code, group=group
        )
    return markets


def _num(value: Any) -> float | None:
    """Socrata sends numbers as strings; blank, non-numeric or non-finite becomes None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        out = float(value)
    else:
        text = str(value).strip().replace(",", "")
        if not text:
            return None
        try:
            out = float(text)
        except ValueError:
            return None
    return out if math.isfinite(out) else None


def _report_date(raw: Any) -> date | None:
    text = str(raw or "").strip()[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def cot_url(report: str, codes: Sequence[str], since: date, limit: int) -> str:
    """SoQL query for one report type: futures-only rows for ``codes`` since ``since``, newest first."""
    fields = ["report_date_as_yyyy_mm_dd", "cftc_contract_market_code", "open_interest_all"]
    for long_field, short_field in COT_GROUPS[report].values():
        fields.extend((long_field, short_field))
    in_list = ",".join("'" + code.replace("'", "''") + "'" for code in codes)
    where = (
        f"cftc_contract_market_code in({in_list}) AND futonly_or_combined='FutOnly' "
        f"AND report_date_as_yyyy_mm_dd >= '{since.isoformat()}T00:00:00.000'"
    )
    base = COT_URL.format(dataset=COT_DATASETS[report])
    return str(
        httpx.URL(
            base,
            params={
                "$select": ",".join(fields),
                "$where": where,
                "$order": "report_date_as_yyyy_mm_dd DESC",
                "$limit": str(limit),
            },
        )
    )


def parse_cot_rows(
    rows: Iterable[Any],
    *,
    markets_by_code: Mapping[str, CotMarket],
    report: str,
    fetched_at: datetime,
    url: str,
) -> list[IndicatorPoint]:
    """Net and net-%-of-open-interest points for the markets of one report type.

    A row is skipped when its market is unknown, its date is unparseable, or the primary group has no
    numeric long/short. ``net_pct_oi`` is emitted only when open interest is a positive number.
    """
    provider = ProviderRef(provider=COT_PROVIDER, url=url, fetched_at=fetched_at)
    points: list[IndicatorPoint] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        market = markets_by_code.get(str(row.get("cftc_contract_market_code") or "").strip())
        if market is None or market.report != report:
            continue
        day = _report_date(row.get("report_date_as_yyyy_mm_dd"))
        if day is None:
            continue
        nets: dict[str, dict[str, float]] = {}
        for group, (long_field, short_field) in COT_GROUPS[report].items():
            long_, short_ = _num(row.get(long_field)), _num(row.get(short_field))
            if long_ is None or short_ is None:
                continue
            nets[group] = {"long": long_, "short": short_, "net": long_ - short_}
        primary = nets.get(market.group)
        if primary is None:
            continue
        open_interest = _num(row.get("open_interest_all"))
        ts = datetime.combine(day, COT_REPORT_TIME)
        meta: dict[str, Any] = {
            "report": report,
            "group": market.group,
            "long": primary["long"],
            "short": primary["short"],
            "open_interest": open_interest,
            "other_groups": {g: v["net"] for g, v in nets.items() if g != market.group},
        }
        points.append(
            IndicatorPoint(
                indicator=f"cot.{market.key}.net",
                ts=ts,
                value=primary["net"],
                label=market.name,
                meta=dict(meta),
                source=provider,
            )
        )
        if open_interest is not None and open_interest > 0:
            points.append(
                IndicatorPoint(
                    indicator=f"cot.{market.key}.net_pct_oi",
                    ts=ts,
                    value=primary["net"] / open_interest * 100.0,
                    label=market.name,
                    meta=dict(meta),
                    source=provider,
                )
            )
    return points


class CftcCotCollector:
    """CFTC Commitments of Traders, one SoQL request per report type (tff, disagg, legacy)."""

    name = "sent.cftc_cot"
    interval_s = 43200
    lock_group: str | None = None

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        markets = load_cot_markets()
        today = ctx.now().astimezone(UTC).date()
        by_report: dict[str, list[CotMarket]] = {}
        for market in markets.values():
            by_report.setdefault(market.report, []).append(market)
        by_code = {m.contract_market_code: m for m in markets.values()}

        points: list[IndicatorPoint] = []
        notes: list[str] = []
        errors: list[Exception] = []
        for report in sorted(by_report):
            group_markets = by_report[report]
            backfill_key = COT_BACKFILL_KEY.format(report=report)
            first_run = ctx.store.kv_get(backfill_key) is None
            since = today - timedelta(days=COT_BACKFILL_DAYS if first_run else COT_INCREMENTAL_DAYS)
            limit = ((today - since).days // 7 + 2) * len(group_markets)
            url = cot_url(report, [m.contract_market_code for m in group_markets], since, limit)
            try:
                res: FetchResult = await ctx.http.get(url, profile="bot")
                rows = res.json()
            except FetchError as exc:
                errors.append(exc)
                continue
            except ValueError as exc:  # malformed JSON
                errors.append(FetchError(url, None, f"malformed JSON: {exc}"))
                continue
            if not isinstance(rows, list):
                errors.append(FetchError(url, res.status, "unexpected payload (not a list)"))
                continue
            if len(rows) >= limit:
                notes.append(f"{report}: response reached $limit={limit}; older rows may be missing")
            points.extend(
                parse_cot_rows(
                    rows, markets_by_code=by_code, report=report, fetched_at=res.fetched_at, url=url
                )
            )
            if first_run:
                ctx.store.kv_set(
                    backfill_key, {"since": since.isoformat(), "completed_at": res.fetched_at.isoformat()}
                )
        if not points and errors:
            raise errors[0]
        upserted = ctx.store.upsert_indicator_points(points)
        notes.extend(str(exc) for exc in errors)
        return CollectorResult(items=upserted, notes=notes)


# ── FINRA daily short sale volume ─────────────────────────────────────────

FINRA_URL = "https://cdn.finra.org/equity/regsho/daily/CNMSshvol{day}.txt"
FINRA_PROVIDER = "finra"
FINRA_GUARD_SCOPE = "finra-daily"
FINRA_HEADER = ["Date", "Symbol", "ShortVolume", "ShortExemptVolume", "TotalVolume", "Market"]
FINRA_TIME = time(21, 0, tzinfo=UTC)  # indicator ts = trade date at 21:00 UTC
FINRA_DAY_PREFIX = "finra.day:"
FINRA_ABSENT_STATUSES = frozenset({403, 404})  # no file for that day: a normal "absent", not a failure
# A missing file is "pending" (re-checked on later runs) until this many calendar days after its trade date,
# then it becomes a final "absent" marker. The brief gives no publication-lag figure; 4 days is a chosen value.
FINRA_FINAL_ABSENT_AFTER_DAYS = 4
# A session's file is not requested before this time on its trade date (or any later time). Probing earlier
# would count publication lag as refusals in HostGuard's finra-daily scope. The 23:00 UTC gate is a chosen value
# (not sourced); pending re-checks cover files published later than it.
FINRA_PUBLISH_UTC = time(23, 0, tzinfo=UTC)
FINRA_RECENT_SESSIONS = 5
FINRA_BACKFILL_PER_RUN = 15
FINRA_BACKFILL_TARGET = 120  # trading days to hold before backfill stops
FINRA_TOP_N = 300
FINRA_CORP_BEFORE_DAYS = 7
FINRA_CORP_AFTER_DAYS = 30
FINRA_LOOKBACK_CALENDAR_DAYS = 260


@dataclass(frozen=True)
class FinraRow:
    symbol: str
    short_volume: float
    short_exempt_volume: float | None
    total_volume: float


def normalize_symbol(raw: Any) -> str | None:
    """Upper-case with share-class separators as ``-``: ``BRK/B`` and ``BRK.B`` both become ``BRK-B``."""
    text = str(raw or "").strip().upper()
    if not text:
        return None
    return text.replace("/", "-").replace(".", "-")


def parse_finra_daily(text: str, *, day: date) -> tuple[list[FinraRow], int]:
    """Rows of one daily file as ``(rows, rejected_count)``.

    Lines that are not six fields (the trailing record count, blanks) are ignored. A row is rejected when
    a volume is missing or non-numeric, TotalVolume is not positive, ShortVolume is negative or exceeds
    TotalVolume, or the trade date does not match ``day``. An unexpected header yields no rows.
    """
    lines = text.splitlines()
    if not lines or [c.strip() for c in lines[0].split("|")] != FINRA_HEADER:
        return [], 0
    stamp = day.strftime("%Y%m%d")
    rows: list[FinraRow] = []
    rejected = 0
    for line in lines[1:]:
        if not line.strip():
            continue
        parts = line.split("|")
        if len(parts) != 6:  # trailing record count or noise
            continue
        symbol = normalize_symbol(parts[1])
        short_volume = _num(parts[2])
        exempt = _num(parts[3])
        total = _num(parts[4])
        if (
            parts[0].strip() != stamp
            or symbol is None
            or short_volume is None
            or total is None
            or total <= 0
            or short_volume < 0
            or short_volume > total
        ):
            rejected += 1
            continue
        rows.append(
            FinraRow(symbol=symbol, short_volume=short_volume, short_exempt_volume=exempt, total_volume=total)
        )
    return rows, rejected


def select_finra_universe(
    rows: Sequence[FinraRow],
    *,
    watchlist: Iterable[str],
    corp_symbols: Iterable[str],
    top_n: int = FINRA_TOP_N,
) -> set[str]:
    """Watchlist, plus symbols with corporate events in the window, plus the ``top_n`` by TotalVolume that day."""
    universe = {s for s in (normalize_symbol(x) for x in watchlist) if s}
    universe |= {s for s in (normalize_symbol(x) for x in corp_symbols) if s}
    ranked = sorted(rows, key=lambda r: (-r.total_volume, r.symbol))
    universe |= {r.symbol for r in ranked[:top_n]}
    return universe


def finra_points(
    rows: Sequence[FinraRow],
    universe: set[str],
    *,
    day: date,
    fetched_at: datetime,
    url: str,
) -> list[IndicatorPoint]:
    """One ratio point per universe symbol. A symbol listed twice in a file keeps its first row."""
    provider = ProviderRef(provider=FINRA_PROVIDER, url=url, fetched_at=fetched_at)
    ts = datetime.combine(day, FINRA_TIME)
    seen: set[str] = set()
    points: list[IndicatorPoint] = []
    for row in rows:
        if row.symbol not in universe or row.symbol in seen:
            continue
        seen.add(row.symbol)
        points.append(
            IndicatorPoint(
                indicator=f"finra.shvol:{row.symbol}",
                ts=ts,
                value=row.short_volume / row.total_volume,
                meta={
                    "short_volume": row.short_volume,
                    "short_exempt_volume": row.short_exempt_volume,
                    "total_volume": row.total_volume,
                },
                source=provider,
            )
        )
    return points


def trading_days_back(today: date, *, lookback_days: int) -> list[date]:
    """XNYS sessions from ``today`` backwards (newest first), inclusive of ``today`` when it is a session."""
    import exchange_calendars as xcals

    calendar = xcals.get_calendar("XNYS")
    return [
        today - timedelta(days=offset)
        for offset in range(lookback_days + 1)
        if calendar.is_session(today - timedelta(days=offset))
    ]


def _day_markers(store: Any) -> dict[date, dict[str, Any]]:
    markers: dict[date, dict[str, Any]] = {}
    for key, value in store.kv_prefix(FINRA_DAY_PREFIX).items():
        try:
            day = date.fromisoformat(key[len(FINRA_DAY_PREFIX) :])
        except ValueError:
            continue
        if isinstance(value, dict):
            markers[day] = value
    return markers


def finra_file_expected(day: date, now: datetime) -> bool:
    """True once ``day``'s file should be published (``FINRA_PUBLISH_UTC`` on that day or any later moment)."""
    return now.astimezone(UTC) >= datetime.combine(day, FINRA_PUBLISH_UTC)


def _is_final(marker: Mapping[str, Any] | None) -> bool:
    """A stored day, or an absent day past ``FINRA_FINAL_ABSENT_AFTER_DAYS``. ``pending`` is not final."""
    return marker is not None and marker.get("status") in {"stored", "absent"}


def select_finra_days(
    sessions: Sequence[date], markers: Mapping[date, Mapping[str, Any]], *, stored_total: int
) -> list[date]:
    """Sessions to fetch this run, oldest first.

    ``sessions`` is newest first. Stored and final-absent markers exclude a day from both the recent window and
    the backfill. A ``pending`` marker (a 403/404 on a recent session, not yet past the grace period) is
    fetched again, so a file published after the first check is picked up. The backfill stops when
    ``stored_total`` plus the selected days reaches the target.
    """
    selected = [d for d in sessions[:FINRA_RECENT_SESSIONS] if not _is_final(markers.get(d))]
    budget = max(0, min(FINRA_BACKFILL_PER_RUN, FINRA_BACKFILL_TARGET - stored_total))
    for day in sessions[FINRA_RECENT_SESSIONS:]:
        if budget <= 0:
            break
        if _is_final(markers.get(day)):
            continue
        selected.append(day)
        budget -= 1
    return sorted(selected)


class FinraShortVolumeCollector:
    """FINRA daily short sale volume: the last 5 sessions not yet settled, then up to 15 older sessions per run
    until 120 stored trading days exist. Sessions are requested only after ``FINRA_PUBLISH_UTC``. A 403/404 is
    an absent day: ``pending`` while it is within ``FINRA_FINAL_ABSENT_AFTER_DAYS`` of its trade date (re-checked
    on later runs), ``absent`` (final) after that. Absent statuses still count as refusals in HostGuard's
    ``finra-daily`` scope (see the http.py boundary noted in the T14 fix report)."""

    name = "sent.finra_shvol"
    interval_s = 21600
    lock_group: str | None = None

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        now = ctx.now().astimezone(UTC)
        today = now.date()
        sessions = [
            d
            for d in trading_days_back(today, lookback_days=FINRA_LOOKBACK_CALENDAR_DAYS)
            if finra_file_expected(d, now)
        ]
        markers = _day_markers(ctx.store)
        stored_total = sum(1 for m in markers.values() if m.get("status") == "stored")
        selected = select_finra_days(sessions, markers, stored_total=stored_total)
        if not selected:
            return CollectorResult(items=0, notes=["all sessions stored or absent"])

        watchlist = ctx.store.get_watchlist()
        corp = ctx.store.query_corp(
            today - timedelta(days=FINRA_CORP_BEFORE_DAYS), today + timedelta(days=FINRA_CORP_AFTER_DAYS)
        )
        corp_symbols = [e.symbol for e in corp if e.symbol]

        items = 0
        stored_days = 0
        absent_days = 0
        notes: list[str] = []
        errors: list[Exception] = []
        for day in selected:
            url = FINRA_URL.format(day=day.strftime("%Y%m%d"))
            try:
                res = await ctx.http.get(url, profile="bot", guard_scope=FINRA_GUARD_SCOPE)
            except HostCoolingDown as exc:
                errors.append(exc)
                notes.append(f"{day}: {exc}")
                break  # the host asked us to stop; do not keep probing it this run
            except FetchError as exc:
                if exc.status in FINRA_ABSENT_STATUSES:
                    absent_days += 1
                    final = (today - day).days >= FINRA_FINAL_ABSENT_AFTER_DAYS
                    attempts = int(markers.get(day, {}).get("attempts", 0)) + 1
                    _mark_day(
                        ctx,
                        day,
                        {
                            "status": "absent" if final else "pending",
                            "http_status": exc.status,
                            "attempts": attempts,
                            "checked_at": now.isoformat(),
                        },
                    )
                else:
                    errors.append(exc)
                    notes.append(f"{day}: {exc}")
                continue
            rows, rejected = parse_finra_daily(res.text, day=day)
            if not rows:
                errors.append(FetchError(url, res.status, "no parsable rows"))
                notes.append(f"{day}: no parsable rows")
                continue
            universe = select_finra_universe(rows, watchlist=watchlist, corp_symbols=corp_symbols)
            day_points = finra_points(rows, universe, day=day, fetched_at=res.fetched_at, url=url)
            items += ctx.store.upsert_indicator_points(day_points)
            stored_days += 1
            _mark_day(
                ctx,
                day,
                {
                    "status": "stored",
                    "rows": len(rows),
                    "rejected": rejected,
                    "universe": len(universe),
                    "points": len(day_points),
                    "checked_at": res.fetched_at.isoformat(),
                },
            )
        if absent_days:
            notes.append(f"absent or not yet published: {absent_days} day(s)")
        if stored_days == 0 and errors:
            raise errors[0]
        return CollectorResult(items=items, notes=notes)


def _mark_day(ctx: CollectorContext, day: date, marker: dict[str, Any]) -> None:
    ctx.store.kv_set(f"{FINRA_DAY_PREFIX}{day.isoformat()}", marker)
