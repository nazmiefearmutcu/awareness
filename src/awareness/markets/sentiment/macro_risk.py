"""Macro risk indicators: FRED credit / conditions / stress series and the US Treasury par yield curve.

Indicators (``IndicatorPoint`` rows, see ``store.upsert_indicator_points``):

* ``fred.<SERIES>`` - FRED value as published. ``ts`` is the observation date at 00:00 UTC;
  ``meta["frequency"]`` is ``"daily"`` or ``"weekly"``. Missing observations (FRED's ``.``) are skipped.
* ``ust.yield:<TENOR>`` - US Treasury par yield (percent) for TENOR in ``1M,3M,6M,1Y,2Y,5Y,10Y,30Y``.
  ``ts`` is the curve date at 21:00 UTC (after the publication time).
* ``ust.slope:2s10s`` - 10Y minus 2Y, percentage points. ``ust.slope:3m10y`` - 10Y minus 3M.
  Both are derived from the same curve row; a slope is absent when either leg is absent for that date.

Parsers are pure functions. Network access happens only in :class:`MacroRiskCollector`, which turns a
failing series or month into a note and raises :class:`FetchError` only when no source succeeded at all.
"""

from __future__ import annotations

import csv
import io
import logging
import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from urllib.parse import urlencode

from lxml import etree

from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.http import FetchError
from awareness.markets.models import IndicatorPoint, ProviderRef

log = logging.getLogger("awareness.markets.macro_risk")

FRED_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
TREASURY_URL = (
    "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml"
    "?data=daily_treasury_yield_curve&field_tdr_date_value_month={yyyymm}"
)
# Series id -> frequency label stored in ``meta``. Order is the request order.
FRED_SERIES: dict[str, str] = {
    "BAMLH0A0HYM2": "daily",  # ICE BofA US High Yield OAS
    "BAMLC0A0CM": "daily",  # ICE BofA US Corporate (IG) OAS
    "NFCI": "weekly",  # Chicago Fed National Financial Conditions Index
    "STLFSI4": "weekly",  # St. Louis Fed Financial Stress Index
    "T10Y2Y": "daily",
    "T10Y3M": "daily",
    "DGS10": "daily",
    "DGS2": "daily",
    "VIXCLS": "daily",  # cross-check only
    "DTWEXBGS": "daily",  # broad trade-weighted dollar index
}
FRED_PROVIDER = "fred"
TREASURY_PROVIDER = "treasury"

# Tenor label -> ``BC_*`` element name in the Treasury XML.
UST_TENORS: dict[str, str] = {
    "1M": "BC_1MONTH",
    "3M": "BC_3MONTH",
    "6M": "BC_6MONTH",
    "1Y": "BC_1YEAR",
    "2Y": "BC_2YEAR",
    "5Y": "BC_5YEAR",
    "10Y": "BC_10YEAR",
    "30Y": "BC_30YEAR",
}
_DATA_NS = "http://schemas.microsoft.com/ado/2007/08/dataservices"
_META_NS = "http://schemas.microsoft.com/ado/2007/08/dataservices/metadata"

FIRST_RUN_LOOKBACK_YEARS = 5  # FRED history requested on the first run
FRED_INCREMENTAL_OVERLAP = timedelta(days=10)  # re-fetched overlap on later runs (revisions)
UST_BACKFILL_MONTHS = 24
UST_DONE_KEY = "sent.macro_risk.ust_done_months"  # kv: list of "YYYYMM" fetched successfully
CURVE_HOUR_UTC = 21


def _to_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text or text == ".":
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def parse_fred_csv(text: str, series: str) -> list[tuple[date, float]]:
    """Parse a ``fredgraph.csv`` body into sorted ``(date, value)`` pairs.

    Blank and ``.`` values are skipped; unparseable dates or values are skipped individually.
    Raises ``ValueError`` when the header does not name the expected series column.
    """
    reader = csv.reader(io.StringIO(text.lstrip("﻿")))
    header = next(reader, None)
    if (
        not header
        or len(header) < 2
        or header[0].strip() != "observation_date"
        or header[1].strip() != series
    ):
        raise ValueError(f"unexpected FRED CSV header for {series}: {header!r}")
    rows: dict[date, float] = {}
    for row in reader:
        if len(row) < 2:
            continue
        try:
            when = date.fromisoformat(row[0].strip())
        except ValueError:
            continue
        value = _to_float(row[1])
        if value is None:
            continue
        rows[when] = value
    return sorted(rows.items())


def parse_treasury_xml(xml_bytes: bytes) -> list[dict[str, Any]]:
    """Parse one month of the Treasury daily par yield curve XML feed.

    Returns one dict per curve date: ``{"date": date, "yields": {tenor: percent}}``. Tenors whose element is
    empty or null are absent from ``yields``. Raises ``ValueError`` on malformed XML.
    """
    parser = etree.XMLParser(resolve_entities=False, no_network=True)  # no XXE, no external fetches
    try:
        root = etree.fromstring(xml_bytes, parser=parser)
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"malformed Treasury XML: {exc}") from exc
    out: list[dict[str, Any]] = []
    for props in root.iter(f"{{{_META_NS}}}properties"):
        date_el = props.find(f"{{{_DATA_NS}}}NEW_DATE")
        if date_el is None or not (date_el.text or "").strip():
            continue
        try:
            when = date.fromisoformat(date_el.text.strip()[:10])
        except ValueError:
            continue
        yields: dict[str, float] = {}
        for tenor, element in UST_TENORS.items():
            child = props.find(f"{{{_DATA_NS}}}{element}")
            if child is None or child.get(f"{{{_META_NS}}}null") == "true":
                continue
            value = _to_float(child.text)
            if value is not None:
                yields[tenor] = value
        out.append({"date": when, "yields": yields})
    out.sort(key=lambda row: row["date"])
    return out


def points_from_fred(
    series: str,
    rows: Sequence[tuple[date, float]],
    *,
    fetched_at: datetime,
    url: str,
) -> list[IndicatorPoint]:
    frequency = FRED_SERIES.get(series, "daily")
    source = ProviderRef(provider=FRED_PROVIDER, url=url, fetched_at=fetched_at)
    return [
        IndicatorPoint(
            indicator=f"fred.{series}",
            ts=datetime.combine(when, time(0, 0), tzinfo=UTC),
            value=value,
            meta={"frequency": frequency},
            source=source,
        )
        for when, value in rows
    ]


def points_from_curve(
    rows: Iterable[Mapping[str, Any]],
    *,
    fetched_at: datetime,
    url: str,
) -> list[IndicatorPoint]:
    """Tenor points plus the 2s10s and 3m10y slopes for each curve date."""
    native = ProviderRef(provider=TREASURY_PROVIDER, url=url, fetched_at=fetched_at)
    derived = ProviderRef(provider=TREASURY_PROVIDER, url=url, fetched_at=fetched_at, basis="derived")
    points: list[IndicatorPoint] = []
    for row in rows:
        when: date = row["date"]
        ts = datetime.combine(when, time(CURVE_HOUR_UTC, 0), tzinfo=UTC)
        yields: Mapping[str, float] = row.get("yields", {})
        for tenor in UST_TENORS:
            if tenor in yields:
                points.append(
                    IndicatorPoint(
                        indicator=f"ust.yield:{tenor}",
                        ts=ts,
                        value=yields[tenor],
                        source=native,
                    )
                )
        if "10Y" in yields and "2Y" in yields:
            points.append(
                IndicatorPoint(
                    indicator="ust.slope:2s10s",
                    ts=ts,
                    value=round(yields["10Y"] - yields["2Y"], 4),
                    meta={"legs": ["10Y", "2Y"]},
                    source=derived,
                )
            )
        if "10Y" in yields and "3M" in yields:
            points.append(
                IndicatorPoint(
                    indicator="ust.slope:3m10y",
                    ts=ts,
                    value=round(yields["10Y"] - yields["3M"], 4),
                    meta={"legs": ["10Y", "3M"]},
                    source=derived,
                )
            )
    return points


def _years_before(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year - years)
    except ValueError:  # 29 February
        return day.replace(year=day.year - years, day=28)


def _month_keys(today: date, count: int) -> list[str]:
    """``YYYYMM`` keys for the ``count`` months ending with ``today``'s month, oldest first."""
    keys: list[str] = []
    year, month = today.year, today.month
    for _ in range(count):
        keys.append(f"{year:04d}{month:02d}")
        month -= 1
        if month == 0:
            month, year = 12, year - 1
    return list(reversed(keys))


def _fred_cosd(latest: Any, today: date) -> date:
    if latest is None:
        return _years_before(today, FIRST_RUN_LOOKBACK_YEARS)
    return latest.ts.date() - FRED_INCREMENTAL_OVERLAP


class MacroRiskCollector:
    """FRED macro risk series and the Treasury yield curve. Runs every six hours."""

    name = "sent.macro_risk"
    interval_s = 21600
    lock_group: str | None = None

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        today = ctx.now().astimezone(UTC).date()
        points: list[IndicatorPoint] = []
        notes: list[str] = []
        succeeded = 0

        for series in FRED_SERIES:
            cosd = _fred_cosd(ctx.store.latest_indicator(f"fred.{series}"), today)
            params = {"id": series, "cosd": cosd.isoformat()}
            full_url = f"{FRED_URL}?{urlencode(params)}"
            try:
                res = await ctx.http.get(FRED_URL, profile="bot", params=params)
                rows = parse_fred_csv(res.text, series)
            except (FetchError, ValueError) as exc:
                notes.append(f"fred.{series}: {exc}")
                log.warning("FRED %s unavailable: %s", series, exc)
                continue
            succeeded += 1
            points.extend(points_from_fred(series, rows, fetched_at=res.fetched_at, url=full_url))

        done: set[str] = set(ctx.store.kv_get(UST_DONE_KEY) or [])
        window = _month_keys(today, UST_BACKFILL_MONTHS)
        recent = {_month_keys(today, 2)[0], window[-1]}
        to_fetch = [key for key in window if key in recent or key not in done]
        done &= set(window)
        for yyyymm in to_fetch:
            url = TREASURY_URL.format(yyyymm=yyyymm)
            try:
                res = await ctx.http.get(url, profile="bot")
                curve = parse_treasury_xml(res.content)
            except (FetchError, ValueError) as exc:
                notes.append(f"treasury.{yyyymm}: {exc}")
                log.warning("Treasury curve %s unavailable: %s", yyyymm, exc)
                continue
            succeeded += 1
            done.add(yyyymm)
            points.extend(points_from_curve(curve, fetched_at=res.fetched_at, url=url))

        if succeeded == 0:
            raise FetchError(FRED_URL, None, "all macro risk sources failed: " + "; ".join(notes))
        count = ctx.store.upsert_indicator_points(points)
        # Persist the done set only after the upsert succeeded, so a failed write never marks months as fetched.
        ctx.store.kv_set(UST_DONE_KEY, sorted(done))
        return CollectorResult(items=count, notes=notes)
