"""Crypto derivatives positioning: funding, open interest, long/short ratios, taker flow, DVOL, put/call OI.

Venues (public, keyless):

* Binance USDⓈ-M futures (``fapi.binance.com``) for ``<BASE>USDT``.
* Bybit v5 linear (``api.bybit.com``) for ``<BASE>USDT``.
* Deribit public API (``www.deribit.com``) for BTC and ETH options only.

Indicators (``ts`` is the provider timestamp in UTC unless noted):

* ``deriv.funding:<BASE>.binance`` - funding rate per 8h as a fraction (history rows plus the current
  ``lastFundingRate`` from premiumIndex, meta ``mark_price``).
* ``deriv.oi:<BASE>.binance`` - sum open interest in contracts, meta ``oi_value_usd``.
* ``deriv.lsr_global:<BASE>.binance`` / ``deriv.lsr_top:<BASE>.binance`` - long/short ratio
  (``longShortRatio``), meta ``long_account`` / ``short_account``.
* ``deriv.taker:<BASE>.binance`` - taker buy/sell volume ratio, meta ``buy_vol`` / ``sell_vol``.
* ``deriv.funding:<BASE>.bybit`` - funding rate history.
* ``deriv.lsr:<BASE>.bybit`` - account long/short ratio, value = ``buyRatio / sellRatio``, meta
  ``buy_ratio`` / ``sell_ratio``.
* ``deriv.oi:<BASE>.bybit`` - open interest, meta ``single_open_interest``.
* ``deriv.dvol:<BASE>.deribit`` - DVOL hourly close (implied volatility index).
* ``deriv.pc_oi:<BASE>.deribit`` - put open interest / call open interest over all listed options, stamped at
  the fetch time floored to the hour, meta ``put_oi``, ``call_oi``, ``instruments``.

Parsers are pure functions of the decoded payload. A venue returning HTTP 403 or 451 (or a host that is
cooling down from earlier refusals) means the venue is unavailable from here: it is noted and the rest of that
venue is skipped for the run. Nothing is routed around it. Per-endpoint failures are notes; a run where every
endpoint failed raises :class:`FetchError` so the scheduler records provider health.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import yaml

from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.config import PACKAGE_DATA_DIR
from awareness.markets.http import FetchError, FetchResult, HostCoolingDown
from awareness.markets.models import IndicatorPoint, ProviderRef

log = logging.getLogger(__name__)

BINANCE_BASE = "https://fapi.binance.com"
BYBIT_BASE = "https://api.bybit.com"
DERIBIT_BASE = "https://www.deribit.com/api/v2/public"
DERIBIT_CURRENCIES: tuple[str, ...] = ("BTC", "ETH")  # SOL has no listed Deribit options (checked 2026-11-29)
DVOL_LOOKBACK = timedelta(days=7)
UNAVAILABLE_STATUSES = frozenset({403, 451})
INTERVAL = "1h"


# ── helpers ───────────────────────────────────────────────────────────────


def _num(value: Any) -> float | None:
    """Finite float from a number or numeric string; blank or malformed values give ``None``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _ms_ts(value: Any) -> datetime | None:
    """UTC datetime from epoch milliseconds (number or string)."""
    millis = _num(value)
    if millis is None:
        return None
    try:
        return datetime.fromtimestamp(millis / 1000.0, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _ref(provider: str, url: str, fetched_at: datetime) -> ProviderRef:
    return ProviderRef(provider=provider, url=url, fetched_at=fetched_at)


def _meta(**fields: Any) -> dict[str, Any]:
    return {key: value for key, value in fields.items() if value is not None}


def _point(
    indicator: str,
    ts: datetime | None,
    value: float | None,
    ref: ProviderRef,
    meta: dict[str, Any] | None = None,
) -> IndicatorPoint | None:
    """A point, or ``None`` when its timestamp or core value is missing (never invented)."""
    if ts is None or value is None:
        return None
    return IndicatorPoint(indicator=indicator, ts=ts, value=value, meta=meta or {}, source=ref)


def _collect(points: Iterable[IndicatorPoint | None]) -> list[IndicatorPoint]:
    return [point for point in points if point is not None]


def _rows(items: Any, what: str) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        raise ValueError(f"expected a list of {what}")
    return [row for row in items if isinstance(row, dict)]


def _object(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("expected a JSON object")
    return payload


def _bybit_list(payload: Any) -> list[dict[str, Any]]:
    body = _object(payload)
    code = body.get("retCode")
    if code != 0:
        raise ValueError(f"retCode {code}: {body.get('retMsg')}")
    result = body.get("result")
    if not isinstance(result, dict):
        raise ValueError("missing result object")
    return _rows(result.get("list"), "rows")


def _deribit_result(payload: Any) -> Any:
    body = _object(payload)
    if "error" in body:
        error = body["error"]
        message = error.get("message") if isinstance(error, dict) else error
        raise ValueError(f"deribit error: {message}")
    if "result" not in body:
        raise ValueError("missing result")
    return body["result"]


# ── parsers (pure) ────────────────────────────────────────────────────────


def parse_binance_premium_index(
    payload: Any, *, base: str, fetched_at: datetime, url: str
) -> list[IndicatorPoint]:
    """Current funding (``lastFundingRate``) stamped at the provider ``time``."""
    body = _object(payload)
    if "code" in body or "msg" in body:
        raise ValueError(f"binance error {body.get('code')}: {body.get('msg')}")
    ts = _ms_ts(body.get("time"))
    value = _num(body.get("lastFundingRate"))
    if ts is None or value is None:
        raise ValueError("premiumIndex body lacks a usable lastFundingRate and time")
    ref = _ref("binance", url, fetched_at)
    next_funding = _ms_ts(body.get("nextFundingTime"))
    meta = _meta(
        mark_price=_num(body.get("markPrice")),
        index_price=_num(body.get("indexPrice")),
        next_funding_time=next_funding.isoformat() if next_funding else None,
    )
    point = _point(f"deriv.funding:{base}.binance", ts, value, ref, meta)
    return _collect([point])


def parse_binance_funding_history(
    payload: Any, *, base: str, fetched_at: datetime, url: str
) -> list[IndicatorPoint]:
    ref = _ref("binance", url, fetched_at)
    return _collect(
        _point(
            f"deriv.funding:{base}.binance",
            _ms_ts(row.get("fundingTime")),
            _num(row.get("fundingRate")),
            ref,
            _meta(mark_price=_num(row.get("markPrice"))),
        )
        for row in _rows(payload, "funding rows")
    )


def parse_binance_open_interest(
    payload: Any, *, base: str, fetched_at: datetime, url: str
) -> list[IndicatorPoint]:
    ref = _ref("binance", url, fetched_at)
    return _collect(
        _point(
            f"deriv.oi:{base}.binance",
            _ms_ts(row.get("timestamp")),
            _num(row.get("sumOpenInterest")),
            ref,
            _meta(oi_value_usd=_num(row.get("sumOpenInterestValue"))),
        )
        for row in _rows(payload, "open interest rows")
    )


def parse_binance_long_short(
    payload: Any, *, base: str, fetched_at: datetime, url: str, indicator: str
) -> list[IndicatorPoint]:
    """Global (``deriv.lsr_global``) or top-trader (``deriv.lsr_top``) long/short account ratio."""
    ref = _ref("binance", url, fetched_at)
    return _collect(
        _point(
            f"{indicator}:{base}.binance",
            _ms_ts(row.get("timestamp")),
            _num(row.get("longShortRatio")),
            ref,
            _meta(long_account=_num(row.get("longAccount")), short_account=_num(row.get("shortAccount"))),
        )
        for row in _rows(payload, "long/short rows")
    )


def parse_binance_taker(payload: Any, *, base: str, fetched_at: datetime, url: str) -> list[IndicatorPoint]:
    ref = _ref("binance", url, fetched_at)
    return _collect(
        _point(
            f"deriv.taker:{base}.binance",
            _ms_ts(row.get("timestamp")),
            _num(row.get("buySellRatio")),
            ref,
            _meta(buy_vol=_num(row.get("buyVol")), sell_vol=_num(row.get("sellVol"))),
        )
        for row in _rows(payload, "taker rows")
    )


def parse_bybit_funding(payload: Any, *, base: str, fetched_at: datetime, url: str) -> list[IndicatorPoint]:
    ref = _ref("bybit", url, fetched_at)
    return _collect(
        _point(
            f"deriv.funding:{base}.bybit",
            _ms_ts(row.get("fundingRateTimestamp")),
            _num(row.get("fundingRate")),
            ref,
        )
        for row in _bybit_list(payload)
    )


def parse_bybit_account_ratio(
    payload: Any, *, base: str, fetched_at: datetime, url: str
) -> list[IndicatorPoint]:
    ref = _ref("bybit", url, fetched_at)
    points: list[IndicatorPoint | None] = []
    for row in _bybit_list(payload):
        buy = _num(row.get("buyRatio"))
        sell = _num(row.get("sellRatio"))
        if not buy or not sell:
            continue  # a ratio needs both sides, each above zero; never invent one
        points.append(
            _point(
                f"deriv.lsr:{base}.bybit",
                _ms_ts(row.get("timestamp")),
                buy / sell,
                ref,
                _meta(buy_ratio=buy, sell_ratio=sell),
            )
        )
    return _collect(points)


def parse_bybit_open_interest(
    payload: Any, *, base: str, fetched_at: datetime, url: str
) -> list[IndicatorPoint]:
    ref = _ref("bybit", url, fetched_at)
    return _collect(
        _point(
            f"deriv.oi:{base}.bybit",
            _ms_ts(row.get("timestamp")),
            _num(row.get("openInterest")),
            ref,
            _meta(single_open_interest=_num(row.get("singleOpenInterest"))),
        )
        for row in _bybit_list(payload)
    )


def parse_deribit_dvol(payload: Any, *, base: str, fetched_at: datetime, url: str) -> list[IndicatorPoint]:
    """DVOL candles ``[ts_ms, open, high, low, close]``; the close is the value."""
    result = _deribit_result(payload)
    data = result.get("data") if isinstance(result, dict) else None
    ref = _ref("deribit", url, fetched_at)
    points: list[IndicatorPoint | None] = []
    for candle in _rows_list(data):
        if len(candle) < 5:
            continue
        points.append(
            _point(
                f"deriv.dvol:{base}.deribit",
                _ms_ts(candle[0]),
                _num(candle[4]),
                ref,
                _meta(open=_num(candle[1]), high=_num(candle[2]), low=_num(candle[3])),
            )
        )
    return _collect(points)


def _rows_list(data: Any) -> list[list[Any]]:
    if not isinstance(data, list):
        raise ValueError("expected a list of DVOL candles")
    return [candle for candle in data if isinstance(candle, list)]


def parse_deribit_put_call_oi(
    payload: Any, *, base: str, fetched_at: datetime, url: str
) -> list[IndicatorPoint]:
    """Put OI / call OI over the base's listed options, stamped at the fetch time floored to the hour."""
    result = _deribit_result(payload)
    if not isinstance(result, list):
        raise ValueError("expected a list of book summaries")
    put_oi = 0.0
    call_oi = 0.0
    instruments = 0
    for row in result:
        if not isinstance(row, dict):
            continue
        name = str(row.get("instrument_name") or "")
        if not name.startswith(f"{base}-"):
            continue
        oi = _num(row.get("open_interest"))
        if oi is None:
            continue
        side = name.rsplit("-", 1)[-1]
        if side == "P":
            put_oi += oi
        elif side == "C":
            call_oi += oi
        else:
            continue
        instruments += 1
    if instruments == 0:
        raise ValueError(f"no {base} option instruments with open interest")
    if call_oi <= 0:
        raise ValueError(f"no {base} call open interest; put/call ratio undefined")
    stamp = fetched_at.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    ref = _ref("deribit", url, fetched_at)
    point = _point(
        f"deriv.pc_oi:{base}.deribit",
        stamp,
        put_oi / call_oi,
        ref,
        {"put_oi": put_oi, "call_oi": call_oi, "instruments": instruments},
    )
    return _collect([point])


# ── collector ─────────────────────────────────────────────────────────────


def crypto_bases(symbols: Iterable[str], config_dir: Path | None = None) -> list[str]:
    """Watchlist symbols that are crypto assets, per the entity dictionary (read-only), in watchlist order."""
    known = _crypto_symbols(config_dir)
    out: list[str] = []
    for raw in symbols:
        symbol = str(raw).strip().upper()
        if symbol in known and symbol not in out:
            out.append(symbol)
    return out


def _crypto_symbols(config_dir: Path | None) -> set[str]:
    roots = [Path(config_dir)] if config_dir is not None else []
    roots.append(PACKAGE_DATA_DIR)
    for root in roots:
        path = root / "entities" / "crypto.yaml"
        if path.exists():
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            return {str(coin["symbol"]).upper() for coin in data.get("coins", []) if isinstance(coin, dict)}
    return set()


def _url(base_url: str, path: str, params: Mapping[str, Any]) -> str:
    return f"{base_url}{path}?{urlencode(params)}"


@dataclass
class _Run:
    points: list[IndicatorPoint] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    ok: int = 0
    unavailable: set[str] = field(default_factory=set)  # venues refused earlier in this run ("binance", ...)


def _unavailable(exc: FetchError) -> bool:
    return isinstance(exc, HostCoolingDown) or exc.status in UNAVAILABLE_STATUSES


async def _endpoint(
    ctx: CollectorContext,
    run: _Run,
    venue: str,
    label: str,
    url: str,
    parse: Callable[..., list[IndicatorPoint]],
    base: str,
) -> str:
    """Fetch and parse one endpoint. Returns ``"ok"``, ``"failed"`` or ``"unavailable"``.

    A response that parses to zero points counts as ``"failed"``: an error body or an empty payload must not
    pass for a healthy endpoint.
    """
    try:
        res: FetchResult = await ctx.http.get(url, profile="bot")
    except FetchError as exc:
        if _unavailable(exc):
            run.unavailable.add(venue)
            run.notes.append(
                f"{label}: venue unavailable from this location (HTTP {exc.status}); skipped for this run"
            )
            return "unavailable"
        run.notes.append(f"{label}: {exc}")
        return "failed"
    try:
        parsed = parse(res.json(), base=base, fetched_at=res.fetched_at, url=url)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        run.notes.append(f"{label}: {exc}")
        return "failed"
    if not parsed:
        run.notes.append(f"{label}: no usable rows in the response")
        return "failed"
    run.points.extend(parsed)
    run.ok += 1
    return "ok"


async def _binance(ctx: CollectorContext, run: _Run, base: str) -> None:
    if "binance" in run.unavailable:
        return  # refused earlier in this run; already noted
    symbol = f"{base}USDT"
    endpoints: list[tuple[str, str, dict[str, Any], Callable[..., list[IndicatorPoint]]]] = [
        ("premiumIndex", "/fapi/v1/premiumIndex", {"symbol": symbol}, parse_binance_premium_index),
        (
            "fundingRate",
            "/fapi/v1/fundingRate",
            {"symbol": symbol, "limit": 100},
            parse_binance_funding_history,
        ),
        (
            "openInterestHist",
            "/futures/data/openInterestHist",
            {"symbol": symbol, "period": INTERVAL, "limit": 200},
            parse_binance_open_interest,
        ),
        (
            "globalLongShortAccountRatio",
            "/futures/data/globalLongShortAccountRatio",
            {"symbol": symbol, "period": INTERVAL, "limit": 200},
            partial(parse_binance_long_short, indicator="deriv.lsr_global"),
        ),
        (
            "topLongShortPositionRatio",
            "/futures/data/topLongShortPositionRatio",
            {"symbol": symbol, "period": INTERVAL, "limit": 200},
            partial(parse_binance_long_short, indicator="deriv.lsr_top"),
        ),
        (
            "takerlongshortRatio",
            "/futures/data/takerlongshortRatio",
            {"symbol": symbol, "period": INTERVAL, "limit": 200},
            parse_binance_taker,
        ),
    ]
    for label, path, params, parse in endpoints:
        outcome = await _endpoint(
            ctx, run, "binance", f"binance {base} {label}", _url(BINANCE_BASE, path, params), parse, base
        )
        if outcome == "unavailable":
            return  # a refused venue is not probed further in this run


async def _bybit(ctx: CollectorContext, run: _Run, base: str) -> None:
    if "bybit" in run.unavailable:
        return
    symbol = f"{base}USDT"
    endpoints: list[tuple[str, str, dict[str, Any], Callable[..., list[IndicatorPoint]]]] = [
        (
            "funding/history",
            "/v5/market/funding/history",
            {"category": "linear", "symbol": symbol, "limit": 100},
            parse_bybit_funding,
        ),
        (
            "account-ratio",
            "/v5/market/account-ratio",
            {"category": "linear", "symbol": symbol, "period": INTERVAL, "limit": 200},
            parse_bybit_account_ratio,
        ),
        (
            "open-interest",
            "/v5/market/open-interest",
            {"category": "linear", "symbol": symbol, "intervalTime": INTERVAL, "limit": 200},
            parse_bybit_open_interest,
        ),
    ]
    for label, path, params, parse in endpoints:
        outcome = await _endpoint(
            ctx, run, "bybit", f"bybit {base} {label}", _url(BYBIT_BASE, path, params), parse, base
        )
        if outcome == "unavailable":
            return


async def _deribit(ctx: CollectorContext, run: _Run, base: str) -> None:
    if "deribit" in run.unavailable:
        return
    if base not in DERIBIT_CURRENCIES:
        run.notes.append(f"deribit {base}: no listed options market in scope (BTC and ETH only)")
        return
    now = ctx.now()
    dvol_params = {
        "currency": base,
        "start_timestamp": int((now - DVOL_LOOKBACK).timestamp() * 1000),
        "end_timestamp": int(now.timestamp() * 1000),
        "resolution": 3600,
    }
    outcome = await _endpoint(
        ctx,
        run,
        "deribit",
        f"deribit {base} dvol",
        _url(DERIBIT_BASE, "/get_volatility_index_data", dvol_params),
        parse_deribit_dvol,
        base,
    )
    if outcome == "unavailable":
        return
    await _endpoint(
        ctx,
        run,
        "deribit",
        f"deribit {base} book_summary",
        _url(DERIBIT_BASE, "/get_book_summary_by_currency", {"currency": base, "kind": "option"}),
        parse_deribit_put_call_oi,
        base,
    )


class CryptoDerivativesCollector:
    """Funding, open interest, long/short, taker flow and implied vol for the crypto watchlist."""

    name = "sent.crypto_derivs"
    interval_s = 3600
    lock_group: str | None = None

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        symbols = ctx.store.get_watchlist() or list(ctx.settings.watchlist)
        bases = crypto_bases(symbols, ctx.settings.config_dir)
        if not bases:
            return CollectorResult(items=0, notes=["no crypto assets on the watchlist"])
        state = _Run()
        for base in bases:
            await _binance(ctx, state, base)
            await _bybit(ctx, state, base)
            await _deribit(ctx, state, base)
        if state.ok == 0:
            raise FetchError(
                BINANCE_BASE, None, "all crypto derivatives endpoints failed: " + "; ".join(state.notes)
            )
        return CollectorResult(items=ctx.store.upsert_indicator_points(state.points), notes=state.notes)
