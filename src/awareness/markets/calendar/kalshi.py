"""Kalshi market-implied macro expectations (v2 T07).

Prediction-market ladders give a market-implied expectation for US releases (CPI, payrolls, unemployment,
GDP) and the Fed funds target. Public, keyless API: ``GET /trade-api/v2/events?series_ticker=<S>&status=open
&with_nested_markets=true``. Series were discovered live on 2026-11-29 via ``/series?category=Economics``.

Method (pure functions below, network only in the collector)
-----------------------------------------------------------
* A market's probability is the mid of the YES bid/ask (``*_dollars`` strings on a 0-1 scale; legacy cents
  accepted) when both are > 0, else the last trade price.
* ``above_ladder`` series: each market is "Above X". Probabilities form a survival function S(x) = P(X > x). The
  ladder is repaired to be non-increasing (pool-adjacent-violators) and the repair is reported.
  * ``median``: the strike where S crosses 0.5, linear interpolation. ``None`` when the ladder does not cross 0.5.
  * ``expected``: mass between adjacent rungs at the midpoint; the mass below the first rung and above the last
    rung is represented by that outermost rung (a documented approximation; nothing is extrapolated).
* ``fed_rate`` series (``KXFED``): the same ladder on the target upper bound. Each rung gives an outcome
  probability ``(T[k-1], T[k]]`` = S(T[k-1]) - S(T[k]); the grid is 0.25 so the outcome is the level ``T[k]``.
  ``expected`` is the probability-weighted level over the interior outcomes (the open tails have no value we can
  state without inventing one); ``most_likely`` is the modal interior outcome.
* An event with total volume 0, or with fewer than two priced markets, is skipped and noted.

Storage: indicator ``kalshi:<event_ticker>``; attach to matching US econ events via ``market_implied``.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any
from urllib.parse import urlencode

from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.http import FetchError
from awareness.markets.models import IndicatorPoint, ProviderRef
from awareness.markets.store import MarketsStore

log = logging.getLogger(__name__)

PROVIDER = "kalshi"
COLLECTOR_NAME = "econ.kalshi"
API_BASE = "https://api.elections.kalshi.com/trade-api/v2"
EVENTS_PATH = "/events"
INDICATOR_PREFIX = "kalshi:"
ATTACH_BEFORE = timedelta(days=4)
ATTACH_AFTER = timedelta(days=1)


@dataclass(frozen=True)
class SeriesSpec:
    ticker: str
    label: str
    title_regex: str  # matched (case-insensitively) against stored ``EconEvent.title``
    unit: str  # "%", "K"
    kind: str  # "above_ladder" | "fed_rate"
    strike_scale: float = 1.0  # strikes are multiplied by this to reach ``unit``

    @property
    def title_pattern(self) -> re.Pattern[str]:
        return _compile(self.title_regex)


@dataclass
class Expectation:
    provider: str
    series: str
    event_ticker: str
    title: str
    close_time: datetime
    unit: str
    ladder: list[dict[str, Any]]  # above: [{"strike", "p_above"}]; fed_rate: [{"low", "high", "p"}]
    expected: float | None
    median: float | None
    url: str
    volume: int | None
    most_likely: float | None = None  # fed_rate only
    fetched_at: datetime | None = None


# Verified live 2026-11-29 (see tests/markets/fixtures/v2/kalshi). "Buckets" series are not in use: every
# selected release is an "Above X" ladder.
SERIES: list[SeriesSpec] = [
    SeriesSpec(
        "KXCPI",
        "CPI m/m",
        r"^(?!.*\bcore\b)(?=.*\b(cpi|consumer price)\b).*(m/m|month[- ]over[- ]month)",
        "%",
        "above_ladder",
    ),
    SeriesSpec(
        "KXCPIYOY",
        "CPI y/y",
        r"^(?!.*\bcore\b)(?=.*\b(cpi|consumer price)\b).*(y/y|year[- ]over[- ]year)",
        "%",
        "above_ladder",
    ),
    SeriesSpec(
        "KXCPICOREYOY",
        "Core CPI y/y",
        r"^(?=.*\bcore\b)(?=.*\b(cpi|consumer price)\b).*(y/y|year[- ]over[- ]year)",
        "%",
        "above_ladder",
    ),
    SeriesSpec("KXPAYROLLS", "Nonfarm payrolls", r"non-?farm|\bnfp\b|payrolls", "K", "above_ladder", 0.001),
    SeriesSpec("KXU3", "Unemployment rate", r"unemployment rate", "%", "above_ladder"),
    SeriesSpec(
        "KXGDP",
        "Real GDP growth",
        r"^(?!.*\b(price|deflator|nominal)\b)(?=.*\bgdp\b)",
        "%",
        "above_ladder",
    ),
    SeriesSpec(
        "KXFED",
        "Fed funds target (upper bound)",
        r"^(?!.*(minutes|speaks|speech)).*(federal funds|interest rate decision|fomc (interest )?rate|rate statement)",
        "%",
        "fed_rate",
    ),
]
SPEC_BY_TICKER: dict[str, SeriesSpec] = {s.ticker: s for s in SERIES}


def _compile(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


def series_url(ticker: str) -> str:
    query = urlencode({"series_ticker": ticker, "status": "open", "with_nested_markets": "true"})
    return f"{API_BASE}{EVENTS_PATH}?{query}"


# ── pure helpers ─────────────────────────────────────────────────────────


def _num(value: Any) -> float | None:
    """A finite number from an int/float or a decimal string (the live API sends ``"0.9600"``)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str) and value.strip():
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _price(market: Mapping[str, Any], name: str) -> float | None:
    """A YES price as a probability in [0, 1].

    The live API (verified 2026-11-29) quotes ``<name>_dollars`` as decimal strings on a 0-1 scale
    (``"0.9600"``); older payloads carried integer cents in ``<name>``. Both are accepted.
    """
    dollars = _num(market.get(f"{name}_dollars"))
    if dollars is not None:
        return dollars
    cents = _num(market.get(name))
    return cents / 100.0 if cents is not None else None


def market_volume(market: Mapping[str, Any]) -> float:
    """Contracts traded: ``volume_fp`` (decimal string, live API) or legacy integer ``volume``."""
    for key in ("volume_fp", "volume"):
        value = _num(market.get(key))
        if value is not None:
            return value
    return 0.0


def market_probability(market: Mapping[str, Any]) -> float | None:
    """Probability in [0, 1]: mid of a two-sided YES quote, else the last trade; ``None`` if unpriced."""
    bid = _price(market, "yes_bid")
    ask = _price(market, "yes_ask")
    if bid is not None and ask is not None and bid > 0 and ask > 0:
        prob: float | None = (bid + ask) / 2.0
    else:
        last = _price(market, "last_price")
        prob = last if last is not None and last > 0 else None
    if prob is None or prob > 1.0:
        return None
    return prob


def monotone_ladder_report(points: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    """Sort by strike and enforce non-increasing ``p_above`` (pool-adjacent-violators). Returns (points, repaired)."""
    ordered = sorted(points, key=lambda p: float(p["strike"]))
    values = [float(p["p_above"]) for p in ordered]
    # Along decreasing strike the survival function must be non-decreasing: isotonic fit on the reversed series.
    blocks: list[list[float]] = []  # [sum, count]
    for value in reversed(values):
        blocks.append([value, 1.0])
        while len(blocks) > 1 and blocks[-2][0] / blocks[-2][1] > blocks[-1][0] / blocks[-1][1]:
            total, count = blocks.pop()
            blocks[-1][0] += total
            blocks[-1][1] += count
    fitted: list[float] = []
    for total, count in blocks:
        fitted.extend([total / count] * int(count))
    fitted.reverse()
    repaired = any(abs(a - b) > 1e-12 for a, b in zip(values, fitted, strict=True))
    out = [
        {"strike": float(p["strike"]), "p_above": min(1.0, max(0.0, f))}
        for p, f in zip(ordered, fitted, strict=True)
    ]
    return out, repaired


def monotone_ladder(points: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return monotone_ladder_report(points)[0]


def _median(ladder: Sequence[Mapping[str, Any]]) -> float | None:
    """Strike where P(X > strike) crosses 0.5 (linear interpolation). ``None`` when the ladder does not cross."""
    for left, right in pairwise(ladder):
        s0, p0 = float(left["strike"]), float(left["p_above"])
        s1, p1 = float(right["strike"]), float(right["p_above"])
        if p0 >= 0.5 >= p1 and p0 != p1:
            return s0 + (p0 - 0.5) * (s1 - s0) / (p0 - p1)
    return None


def _expected_above(ladder: Sequence[Mapping[str, Any]]) -> float | None:
    """Probability-weighted expectation over the survival ladder (midpoints; outermost rung for the tails)."""
    if len(ladder) < 2:
        return None
    strikes = [float(p["strike"]) for p in ladder]
    surv = [float(p["p_above"]) for p in ladder]
    mass_total = 0.0
    weighted = 0.0
    below = 1.0 - surv[0]
    weighted += below * strikes[0]
    mass_total += below
    for k in range(len(ladder) - 1):
        mass = surv[k] - surv[k + 1]
        weighted += mass * (strikes[k] + strikes[k + 1]) / 2.0
        mass_total += mass
    weighted += surv[-1] * strikes[-1]
    mass_total += surv[-1]
    if mass_total <= 0:
        return None
    return weighted / mass_total


def _fed_buckets(ladder: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Outcome buckets (low, high] on the target upper bound; the open tails carry ``low`` or ``high`` = None."""
    buckets: list[dict[str, Any]] = []
    previous: float | None = None
    surv_prev = 1.0
    for point in ladder:
        strike = float(point["strike"])
        surv = float(point["p_above"])
        buckets.append({"low": previous, "high": strike, "p": max(0.0, surv_prev - surv)})
        previous, surv_prev = strike, surv
    buckets.append({"low": previous, "high": None, "p": max(0.0, surv_prev)})
    # the first bucket is "at or below the first rung": its low edge is open
    buckets[0]["low"] = None
    return buckets


def _fed_summary(buckets: Sequence[Mapping[str, Any]]) -> tuple[float | None, float | None]:
    interior = [b for b in buckets if b["low"] is not None and b["high"] is not None]
    total = sum(float(b["p"]) for b in interior)
    if total <= 0:
        return None, None
    expected = sum(float(b["p"]) * float(b["high"]) for b in interior) / total
    modal = max(interior, key=lambda b: float(b["p"]))
    return expected, float(modal["high"])


def expectation_to_dict(expectation: Expectation) -> dict[str, Any]:
    data = asdict(expectation)
    data["close_time"] = expectation.close_time.isoformat()
    data["fetched_at"] = expectation.fetched_at.isoformat() if expectation.fetched_at else None
    return data


def _event_expectation(
    event: Mapping[str, Any],
    spec: SeriesSpec,
    *,
    fetched_at: datetime,
    url: str,
    notes: list[str],
) -> Expectation | None:
    ticker = str(event.get("event_ticker") or "")
    markets = [m for m in (event.get("markets") or []) if isinstance(m, Mapping)]
    if not ticker or not markets:
        notes.append(f"{spec.ticker}: event without ticker or markets skipped")
        return None
    volume = int(sum(market_volume(m) for m in markets))
    if volume == 0:
        notes.append(f"{ticker}: skipped, no volume traded yet")
        return None
    closes = [c for c in (_parse_ts(m.get("close_time")) for m in markets) if c is not None]
    if not closes:
        notes.append(f"{ticker}: skipped, no close time")
        return None
    rungs: dict[float, float] = {}
    for market in markets:
        if market.get("strike_type") != "greater":
            continue
        strike = _num(market.get("floor_strike"))
        prob = market_probability(market)
        if strike is None or prob is None:
            continue
        rungs.setdefault(strike * spec.strike_scale, prob)
    if len(rungs) < 2:
        notes.append(f"{ticker}: skipped, fewer than 2 priced markets")
        return None
    ladder, repaired = monotone_ladder_report([{"strike": s, "p_above": p} for s, p in sorted(rungs.items())])
    if repaired:
        notes.append(f"{ticker}: ladder repaired to be non-increasing")
    median = _median(ladder)
    if spec.kind == "fed_rate":
        buckets = _fed_buckets(ladder)
        expected, most_likely = _fed_summary(buckets)
        out_ladder: list[dict[str, Any]] = buckets
    else:
        expected = _expected_above(ladder)
        most_likely = None
        out_ladder = ladder
    return Expectation(
        provider=PROVIDER,
        series=spec.ticker,
        event_ticker=ticker,
        title=str(event.get("title") or ticker),
        close_time=min(closes),
        unit=spec.unit,
        ladder=out_ladder,
        expected=expected,
        median=median,
        url=url,
        volume=volume,
        most_likely=most_likely,
        fetched_at=fetched_at,
    )


def parse_events(
    payload: Mapping[str, Any],
    *,
    series_spec: SeriesSpec,
    fetched_at: datetime,
    url: str,
    notes: list[str] | None = None,
) -> list[Expectation]:
    """Expectations for every priced event of one series payload. Skipped events are appended to ``notes``."""
    sink: list[str] = notes if notes is not None else []
    out: list[Expectation] = []
    for event in payload.get("events") or []:
        if not isinstance(event, Mapping):
            continue
        expectation = _event_expectation(event, series_spec, fetched_at=fetched_at, url=url, notes=sink)
        if expectation is not None:
            out.append(expectation)
    return out


# ── attach to econ events ───────────────────────────────────────────────


def _market_implied(expectation: Expectation) -> dict[str, Any]:
    return {
        "provider": PROVIDER,
        "series": expectation.series,
        "event_ticker": expectation.event_ticker,
        "median": expectation.median,
        "expected": expectation.expected,
        "unit": expectation.unit,
        "close_time": expectation.close_time.isoformat(),
        "url": expectation.url,
        "as_of": expectation.fetched_at.isoformat() if expectation.fetched_at else None,
    }


def attach_market_implied(store: MarketsStore, expectations: Sequence[Expectation]) -> int:
    """Set ``market_implied`` on matching stored US econ events. Returns the number of events updated.

    An event matches an expectation when its title matches the series regex and ``scheduled_at`` lies within
    ``[close_time - 4 days, close_time + 1 day]``. When several expectations match one event, the nearest
    ``close_time`` wins. Uses ``upsert_econ_events`` directly (``store_merge`` would keep the stored field).
    """
    usable = [e for e in expectations if e.series in SPEC_BY_TICKER]
    if not usable:
        return 0
    start = min(e.close_time for e in usable) - ATTACH_BEFORE
    end = max(e.close_time for e in usable) + ATTACH_AFTER
    updates = []
    for event in store.query_econ(start, end, countries=["US"]):
        best: tuple[float, Expectation] | None = None
        for expectation in usable:
            if not SPEC_BY_TICKER[expectation.series].title_pattern.search(event.title):
                continue
            if not (
                expectation.close_time - ATTACH_BEFORE
                <= event.scheduled_at
                <= expectation.close_time + ATTACH_AFTER
            ):
                continue
            distance = abs((event.scheduled_at - expectation.close_time).total_seconds())
            if best is None or distance < best[0]:
                best = (distance, expectation)
        if best is not None:
            updates.append(event.model_copy(update={"market_implied": _market_implied(best[1])}))
    store.upsert_econ_events(updates)
    return len(updates)


# ── collector ────────────────────────────────────────────────────────────


class KalshiExpectationsCollector:
    """One events request per series per run; a failing series is a note, all failing raises."""

    name = COLLECTOR_NAME
    interval_s = 1800
    lock_group: str | None = None

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        notes: list[str] = []
        incoming: list[Expectation] = []
        failed: list[str] = []
        for spec in SERIES:
            url = series_url(spec.ticker)
            try:
                response = await ctx.http.get(url, profile="bot")
                payload = response.json()
            except (FetchError, ValueError) as exc:
                failed.append(spec.ticker)
                notes.append(f"{spec.ticker}: fetch failed ({exc})")
                ctx.log.warning("kalshi %s failed: %s", spec.ticker, exc)
                continue
            if not isinstance(payload, Mapping):
                failed.append(spec.ticker)
                notes.append(f"{spec.ticker}: unexpected payload shape")
                continue
            incoming.extend(
                parse_events(payload, series_spec=spec, fetched_at=response.fetched_at, url=url, notes=notes)
            )
        if len(failed) == len(SERIES):
            raise FetchError(f"{API_BASE}{EVENTS_PATH}", None, "every Kalshi series failed")

        points: list[IndicatorPoint] = []
        for expectation in incoming:
            value = expectation.median if expectation.median is not None else expectation.expected
            if value is None or expectation.fetched_at is None:
                notes.append(f"{expectation.event_ticker}: no median or expected value, not stored")
                continue
            points.append(
                IndicatorPoint(
                    indicator=f"{INDICATOR_PREFIX}{expectation.event_ticker}",
                    ts=expectation.fetched_at.replace(second=0, microsecond=0),
                    value=float(value),
                    label=expectation.title,
                    meta=expectation_to_dict(expectation),
                    source=ProviderRef(
                        provider=PROVIDER, url=expectation.url, fetched_at=expectation.fetched_at
                    ),
                )
            )
        stored = ctx.store.upsert_indicator_points(points)
        matched = attach_market_implied(ctx.store, incoming)
        notes.append(f"matched {matched} econ event(s)")
        if failed:
            notes.append(f"{len(failed)} of {len(SERIES)} series failed")
        return CollectorResult(items=stored, notes=notes)


__all__ = [
    "SERIES",
    "Expectation",
    "KalshiExpectationsCollector",
    "SeriesSpec",
    "attach_market_implied",
    "expectation_to_dict",
    "market_probability",
    "monotone_ladder",
    "monotone_ladder_report",
    "parse_events",
    "series_url",
]
