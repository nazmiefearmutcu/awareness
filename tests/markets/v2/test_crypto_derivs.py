"""CryptoDerivativesCollector: parsers on recorded payloads, 403/451 handling, collector run with a fake fetcher."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import FetchError, FetchResult, HostCoolingDown
from awareness.markets.sentiment.crypto_derivs import (
    BINANCE_BASE,
    BYBIT_BASE,
    CryptoDerivativesCollector,
    crypto_bases,
    parse_binance_funding_history,
    parse_binance_long_short,
    parse_binance_open_interest,
    parse_binance_premium_index,
    parse_binance_taker,
    parse_bybit_account_ratio,
    parse_bybit_funding,
    parse_bybit_open_interest,
    parse_deribit_dvol,
    parse_deribit_put_call_oi,
)
from awareness.markets.store import MarketsStore

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "v2" / "crypto"
FETCHED_AT = datetime(2026, 11, 29, 10, 42, 17, tzinfo=UTC)
URL = "https://example.test/endpoint"


def _load(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _ms(value: Any) -> datetime:
    return datetime.fromtimestamp(int(value) / 1000, tz=UTC)


# ── parsers on recorded payloads ──────────────────────────────────────────


def test_binance_premium_index_current_funding_and_mark() -> None:
    points = parse_binance_premium_index(
        _load("binance_premium_index_btc"), base="BTC", fetched_at=FETCHED_AT, url=URL
    )
    assert len(points) == 1
    point = points[0]
    assert point.indicator == "deriv.funding:BTC.binance"
    assert point.value == pytest.approx(0.00006922)
    assert point.ts == datetime.fromtimestamp(1795903281000 / 1000, tz=UTC)
    assert point.meta["mark_price"] == pytest.approx(59339.50245652)
    assert point.meta["index_price"] == pytest.approx(59361.63130435)
    assert point.source.provider == "binance"
    assert point.source.url == URL
    assert point.source.fetched_at == FETCHED_AT


def test_binance_funding_history_maps_fraction_and_fundingtime() -> None:
    rows = _load("binance_funding_rate_btc")
    points = parse_binance_funding_history(rows, base="BTC", fetched_at=FETCHED_AT, url=URL)
    assert len(points) == len(rows) == 30
    first = points[0]
    assert first.indicator == "deriv.funding:BTC.binance"
    assert first.value == pytest.approx(0.0001)
    assert first.ts == _ms(rows[0]["fundingTime"])
    assert first.meta["mark_price"] == pytest.approx(float(rows[0]["markPrice"]))


def test_binance_open_interest_contracts_with_usd_meta() -> None:
    rows = _load("binance_oi_hist_btc")
    points = parse_binance_open_interest(rows, base="BTC", fetched_at=FETCHED_AT, url=URL)
    assert len(points) == 30
    assert points[0].indicator == "deriv.oi:BTC.binance"
    assert points[0].value == pytest.approx(float(rows[0]["sumOpenInterest"]))
    assert points[0].meta["oi_value_usd"] == pytest.approx(float(rows[0]["sumOpenInterestValue"]))
    assert points[0].ts == _ms(rows[0]["timestamp"])


def test_binance_global_and_top_long_short_use_their_own_ids() -> None:
    glob = parse_binance_long_short(
        _load("binance_global_lsr_btc"),
        base="BTC",
        fetched_at=FETCHED_AT,
        url=URL,
        indicator="deriv.lsr_global",
    )
    top = parse_binance_long_short(
        _load("binance_top_lsr_btc"), base="BTC", fetched_at=FETCHED_AT, url=URL, indicator="deriv.lsr_top"
    )
    assert glob[0].indicator == "deriv.lsr_global:BTC.binance"
    assert top[0].indicator == "deriv.lsr_top:BTC.binance"
    assert glob[0].value == pytest.approx(3.0096)
    assert glob[0].meta["long_account"] == pytest.approx(0.7506)
    assert glob[0].meta["short_account"] == pytest.approx(0.2494)


def test_binance_taker_ratio_and_volumes() -> None:
    rows = _load("binance_taker_btc")
    points = parse_binance_taker(rows, base="BTC", fetched_at=FETCHED_AT, url=URL)
    assert points[0].indicator == "deriv.taker:BTC.binance"
    assert points[0].value == pytest.approx(1.1997)
    assert points[0].meta["buy_vol"] == pytest.approx(6248.45)
    assert points[0].meta["sell_vol"] == pytest.approx(5208.23)


def test_bybit_funding_and_open_interest() -> None:
    funding = parse_bybit_funding(_load("bybit_funding_btc"), base="BTC", fetched_at=FETCHED_AT, url=URL)
    assert funding[0].indicator == "deriv.funding:BTC.bybit"
    assert funding[0].value == pytest.approx(-0.00001516)
    assert funding[0].ts == datetime.fromtimestamp(1795881600000 / 1000, tz=UTC)
    assert funding[0].source.provider == "bybit"

    oi = parse_bybit_open_interest(_load("bybit_oi_btc"), base="BTC", fetched_at=FETCHED_AT, url=URL)
    assert len(oi) == 30
    assert oi[0].indicator == "deriv.oi:BTC.bybit"
    assert oi[0].value == pytest.approx(69944.456)
    assert oi[0].meta["single_open_interest"] == pytest.approx(34972.228)


def test_bybit_account_ratio_is_buy_over_sell() -> None:
    points = parse_bybit_account_ratio(
        _load("bybit_account_ratio_btc"), base="BTC", fetched_at=FETCHED_AT, url=URL
    )
    assert len(points) == 30
    assert points[0].indicator == "deriv.lsr:BTC.bybit"
    assert points[0].value == pytest.approx(0.7229 / 0.2771)
    assert points[0].meta == {"buy_ratio": pytest.approx(0.7229), "sell_ratio": pytest.approx(0.2771)}


def test_bybit_error_retcode_raises() -> None:
    with pytest.raises(ValueError, match="retCode 10001"):
        parse_bybit_funding(
            {"retCode": 10001, "retMsg": "params error", "result": {}},
            base="BTC",
            fetched_at=FETCHED_AT,
            url=URL,
        )


def test_deribit_dvol_close_is_value_and_ohlc_meta() -> None:
    rows = _load("deribit_dvol_btc")["result"]["data"]
    points = parse_deribit_dvol(_load("deribit_dvol_btc"), base="BTC", fetched_at=FETCHED_AT, url=URL)
    assert len(points) == 30
    assert points[0].indicator == "deriv.dvol:BTC.deribit"
    assert points[0].value == pytest.approx(rows[0][4])
    assert points[0].meta == {"open": rows[0][1], "high": rows[0][2], "low": rows[0][3]}
    assert points[0].ts == _ms(rows[0][0])


def test_deribit_dvol_error_payload_raises() -> None:
    with pytest.raises(ValueError, match="deribit error"):
        parse_deribit_dvol(
            {"jsonrpc": "2.0", "error": {"code": 10001, "message": "boom"}},
            base="BTC",
            fetched_at=FETCHED_AT,
            url=URL,
        )


def test_deribit_put_call_oi_aggregates_puts_over_calls_on_the_fixture() -> None:
    payload = _load("deribit_book_summary_btc")
    puts = [
        r
        for r in payload["result"]
        if r["instrument_name"].startswith("BTC-") and r["instrument_name"].endswith("-P")
    ]
    calls = [
        r
        for r in payload["result"]
        if r["instrument_name"].startswith("BTC-") and r["instrument_name"].endswith("-C")
    ]
    put_oi = sum(r["open_interest"] for r in puts)
    call_oi = sum(r["open_interest"] for r in calls)
    assert puts and calls  # the trimmed fixture holds both sides

    points = parse_deribit_put_call_oi(
        payload, base="BTC", fetched_at=datetime(2026, 11, 29, 10, 42, 17, tzinfo=UTC), url=URL
    )
    assert len(points) == 1
    point = points[0]
    assert point.indicator == "deriv.pc_oi:BTC.deribit"
    assert point.value == pytest.approx(put_oi / call_oi)
    assert point.meta["put_oi"] == pytest.approx(put_oi)
    assert point.meta["call_oi"] == pytest.approx(call_oi)
    assert point.meta["instruments"] == len(puts) + len(calls)
    # stamped at the fetch time floored to the hour
    assert point.ts == datetime(2026, 11, 29, 10, 0, 0, tzinfo=UTC)


def test_deribit_put_call_ignores_other_currencies_and_rejects_empty_side() -> None:
    result = [
        {"instrument_name": "ETH-25JUN27-1700-C", "open_interest": 10.0},
        {"instrument_name": "BTC-26MAR27-40000-P", "open_interest": 5.0},
    ]
    with pytest.raises(ValueError, match="call open interest"):
        parse_deribit_put_call_oi({"result": result}, base="BTC", fetched_at=FETCHED_AT, url=URL)


def test_missing_and_blank_values_are_skipped_not_invented() -> None:
    rows = [
        {"fundingTime": 1793030400000, "fundingRate": "", "markPrice": "1"},
        {"fundingTime": None, "fundingRate": "0.0001"},
        {"fundingTime": 1793059200000, "fundingRate": "0.0002"},
        "not-a-row",
    ]
    points = parse_binance_funding_history(rows, base="BTC", fetched_at=FETCHED_AT, url=URL)
    assert [p.value for p in points] == [pytest.approx(0.0002)]


def test_bybit_ratio_with_zero_sell_side_is_skipped() -> None:
    payload = {
        "retCode": 0,
        "retMsg": "OK",
        "result": {
            "list": [
                {"buyRatio": "0.5", "sellRatio": "0", "timestamp": "1795903200000"},
                {"buyRatio": "0.6", "sellRatio": "0.4", "timestamp": "1795899600000"},
            ]
        },
    }
    points = parse_bybit_account_ratio(payload, base="BTC", fetched_at=FETCHED_AT, url=URL)
    assert [p.value for p in points] == [pytest.approx(1.5)]


def test_non_list_payload_is_a_provider_failure() -> None:
    with pytest.raises(ValueError):
        parse_binance_taker(
            {"code": -1121, "msg": "Invalid symbol."}, base="BTC", fetched_at=FETCHED_AT, url=URL
        )


def test_crypto_bases_filters_the_watchlist_to_crypto_entities() -> None:
    assert crypto_bases(["AAPL", "btc", "ETH", "SPY", "SOL", "BRK-B"]) == ["BTC", "ETH", "SOL"]


# ── collector run with a fake fetcher ─────────────────────────────────────


class FakeFetcher:
    """Serves recorded payloads by ``path|symbol`` (``symbol`` or ``currency`` query value). Unknown routes 404."""

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    async def get(self, url: str, **_: Any) -> FetchResult:
        self.calls.append(url)
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        ident = (query.get("symbol") or query.get("currency") or [""])[0]
        key = f"{parts.scheme}://{parts.netloc}{parts.path}"
        route_key = f"{key}|{ident}" if ident else key
        if route_key not in self.routes:
            raise FetchError(url, 404, "no fake route")
        route = self.routes[route_key]
        if isinstance(route, FetchError):
            raise FetchError(url, route.status, route.message)
        return FetchResult(
            url=url,
            status=200,
            content=json.dumps(route).encode("utf-8"),
            headers={"content-type": "application/json"},
            fetched_at=FETCHED_AT,
        )


DERIBIT_BASE = "https://www.deribit.com/api/v2/public"
BTC_ROUTES: dict[str, Any] = {
    f"{BINANCE_BASE}/fapi/v1/premiumIndex|BTCUSDT": _load("binance_premium_index_btc"),
    f"{BINANCE_BASE}/fapi/v1/fundingRate|BTCUSDT": _load("binance_funding_rate_btc"),
    f"{BINANCE_BASE}/futures/data/openInterestHist|BTCUSDT": _load("binance_oi_hist_btc"),
    f"{BINANCE_BASE}/futures/data/globalLongShortAccountRatio|BTCUSDT": _load("binance_global_lsr_btc"),
    f"{BINANCE_BASE}/futures/data/topLongShortPositionRatio|BTCUSDT": _load("binance_top_lsr_btc"),
    f"{BINANCE_BASE}/futures/data/takerlongshortRatio|BTCUSDT": _load("binance_taker_btc"),
    f"{BYBIT_BASE}/v5/market/funding/history|BTCUSDT": _load("bybit_funding_btc"),
    f"{BYBIT_BASE}/v5/market/account-ratio|BTCUSDT": _load("bybit_account_ratio_btc"),
    f"{BYBIT_BASE}/v5/market/open-interest|BTCUSDT": _load("bybit_oi_btc"),
    f"{DERIBIT_BASE}/get_volatility_index_data|BTC": _load("deribit_dvol_btc"),
    f"{DERIBIT_BASE}/get_book_summary_by_currency|BTC": _load("deribit_book_summary_btc"),
}


def _context(
    tmp_path: Path, fetcher: FakeFetcher, watchlist: list[str]
) -> tuple[CollectorContext, MarketsStore]:
    store = MarketsStore(tmp_path / "m.sqlite")
    store.set_watchlist(watchlist)
    settings = MarketsSettings(
        data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon", watchlist=watchlist
    )
    ctx = CollectorContext(
        settings=settings,
        store=store,
        http=fetcher,
        registry=None,
        now=lambda: FETCHED_AT,  # type: ignore[arg-type]
    )
    return ctx, store


def test_collector_metadata() -> None:
    collector = CryptoDerivativesCollector()
    assert collector.name == "sent.crypto_derivs"
    assert collector.interval_s == 3600
    assert collector.lock_group is None


async def test_collector_run_stores_btc_points_and_notes_missing_eth(tmp_path: Path) -> None:
    fetcher = FakeFetcher(BTC_ROUTES)
    ctx, store = _context(tmp_path, fetcher, ["BTC", "ETH", "AAPL"])
    result = await CryptoDerivativesCollector().run(ctx)

    # BTC: 6 Binance + 3 Bybit + 2 Deribit requests. ETH has no fake routes, so each ETH request 404s into a note.
    btc_calls = [c for c in fetcher.calls if "BTCUSDT" in c or "currency=BTC" in c]
    assert len(btc_calls) == 11
    assert all("AAPL" not in c for c in fetcher.calls)
    assert store.latest_indicator("deriv.funding:ETH.binance") is None
    assert result.items > 0
    assert any(note.startswith("binance ETH") for note in result.notes)
    assert any("deribit ETH" in note for note in result.notes)

    funding = store.query_indicator("deriv.funding:BTC.binance")
    assert funding and funding[0].source.provider == "binance"
    assert store.latest_indicator("deriv.pc_oi:BTC.deribit") is not None
    assert store.latest_indicator("deriv.dvol:BTC.deribit") is not None
    assert store.latest_indicator("deriv.lsr_top:BTC.binance") is not None
    assert store.latest_indicator("deriv.lsr:BTC.bybit") is not None
    assert store.latest_indicator("deriv.oi:BTC.bybit") is not None


async def test_binance_451_is_a_note_and_other_venues_continue(tmp_path: Path) -> None:
    routes = dict(BTC_ROUTES)
    for key in list(routes):
        if key.startswith(BINANCE_BASE):
            routes[key] = FetchError(key, 451, "Unavailable For Legal Reasons")
    fetcher = FakeFetcher(routes)
    ctx, store = _context(tmp_path, fetcher, ["BTC"])
    result = await CryptoDerivativesCollector().run(ctx)

    binance_calls = [c for c in fetcher.calls if c.startswith(BINANCE_BASE)]
    assert len(binance_calls) == 1  # the refused venue is not probed further in this run
    assert any("binance BTC premiumIndex" in n and "unavailable" in n for n in result.notes)
    assert store.latest_indicator("deriv.funding:BTC.bybit") is not None
    assert store.latest_indicator("deriv.pc_oi:BTC.deribit") is not None
    assert store.latest_indicator("deriv.funding:BTC.binance") is None


async def test_everything_failing_raises_fetch_error(tmp_path: Path) -> None:
    routes = {key: FetchError(key, 403, "forbidden") for key in BTC_ROUTES}
    ctx, store = _context(tmp_path, FakeFetcher(routes), ["BTC"])
    with pytest.raises(FetchError, match="all crypto derivatives endpoints failed"):
        await CryptoDerivativesCollector().run(ctx)
    assert store.query_indicator("deriv.oi:BTC.binance") == []


async def test_no_crypto_on_watchlist_is_a_noted_empty_run(tmp_path: Path) -> None:
    fetcher = FakeFetcher({})
    ctx, _ = _context(tmp_path, fetcher, ["AAPL", "SPY"])
    result = await CryptoDerivativesCollector().run(ctx)
    assert result.items == 0
    assert fetcher.calls == []
    assert result.notes == ["no crypto assets on the watchlist"]


def test_bybit_ratio_with_zero_buy_side_is_skipped() -> None:
    payload = {
        "retCode": 0,
        "retMsg": "OK",
        "result": {
            "list": [
                {"buyRatio": "0", "sellRatio": "0.3", "timestamp": "1795903200000"},
                {"buyRatio": "0.6", "sellRatio": "0.4", "timestamp": "1795899600000"},
            ]
        },
    }
    points = parse_bybit_account_ratio(payload, base="BTC", fetched_at=FETCHED_AT, url=URL)
    assert [p.value for p in points] == [pytest.approx(1.5)]


def test_binance_premium_index_error_body_raises_not_empty_success() -> None:
    with pytest.raises(ValueError, match="binance error -1121"):
        parse_binance_premium_index(
            {"code": -1121, "msg": "Invalid symbol."}, base="BTC", fetched_at=FETCHED_AT, url=URL
        )


def test_binance_premium_index_without_rate_or_time_raises() -> None:
    with pytest.raises(ValueError, match="lacks a usable"):
        parse_binance_premium_index(
            {"symbol": "BTCUSDT", "markPrice": "59339.5", "lastFundingRate": ""},
            base="BTC",
            fetched_at=FETCHED_AT,
            url=URL,
        )


async def test_premium_index_error_body_is_a_failed_run(tmp_path: Path) -> None:
    routes: dict[str, Any] = {
        f"{BINANCE_BASE}/fapi/v1/premiumIndex|BTCUSDT": {"code": -1121, "msg": "Invalid symbol."}
    }
    ctx, store = _context(tmp_path, FakeFetcher(routes), ["BTC"])
    with pytest.raises(FetchError, match="all crypto derivatives endpoints failed"):
        await CryptoDerivativesCollector().run(ctx)
    assert store.latest_indicator("deriv.funding:BTC.binance") is None


async def test_zero_point_response_counts_as_failed_endpoint(tmp_path: Path) -> None:
    # Bybit answers with rows whose buy side is zero: no usable point, so the only endpoint is a failure.
    zero_buy = {
        "retCode": 0,
        "retMsg": "OK",
        "result": {"list": [{"buyRatio": "0", "sellRatio": "0.4", "timestamp": "1795899600000"}]},
    }
    routes: dict[str, Any] = {f"{BYBIT_BASE}/v5/market/account-ratio|BTCUSDT": zero_buy}
    ctx, _ = _context(tmp_path, FakeFetcher(routes), ["BTC"])
    with pytest.raises(FetchError, match="all crypto derivatives endpoints failed"):
        await CryptoDerivativesCollector().run(ctx)


async def test_refused_venue_is_skipped_for_every_base_in_the_run(tmp_path: Path) -> None:
    routes = dict(BTC_ROUTES)
    for key in list(routes):
        if key.startswith(BINANCE_BASE):
            routes[key] = FetchError(key, 451, "Unavailable For Legal Reasons")
    fetcher = FakeFetcher(routes)
    ctx, store = _context(tmp_path, fetcher, ["BTC", "ETH"])
    result = await CryptoDerivativesCollector().run(ctx)

    binance_calls = [c for c in fetcher.calls if c.startswith(BINANCE_BASE)]
    assert len(binance_calls) == 1  # one probe for the whole run, not one per base
    assert sum("venue unavailable" in n for n in result.notes) == 1
    assert store.latest_indicator("deriv.funding:BTC.bybit") is not None


async def test_binance_403_is_venue_unavailable_and_other_venues_continue(tmp_path: Path) -> None:
    routes = dict(BTC_ROUTES)
    for key in list(routes):
        if key.startswith(BINANCE_BASE):
            routes[key] = FetchError(key, 403, "forbidden")
    fetcher = FakeFetcher(routes)
    ctx, store = _context(tmp_path, fetcher, ["BTC"])
    result = await CryptoDerivativesCollector().run(ctx)

    binance_calls = [c for c in fetcher.calls if c.startswith(BINANCE_BASE)]
    assert len(binance_calls) == 1  # the refused venue is not probed further in this run
    assert any("binance BTC premiumIndex" in n and "venue unavailable" in n for n in result.notes)
    assert store.latest_indicator("deriv.funding:BTC.binance") is None
    assert store.latest_indicator("deriv.funding:BTC.bybit") is not None
    assert store.latest_indicator("deriv.oi:BTC.bybit") is not None
    assert store.latest_indicator("deriv.pc_oi:BTC.deribit") is not None
    assert store.latest_indicator("deriv.dvol:BTC.deribit") is not None


class _CoolingFetcher(FakeFetcher):
    """Raises the real HostCoolingDown type for every Binance URL, as HostGuard does after repeated refusals."""

    async def get(self, url: str, **kwargs: Any) -> FetchResult:
        if url.startswith(BINANCE_BASE):
            self.calls.append(url)
            raise HostCoolingDown(
                url, "fapi.binance.com", datetime(2026, 11, 29, 16, 42, 17, tzinfo=UTC), "refused"
            )
        return await super().get(url, **kwargs)


async def test_binance_host_cooldown_is_venue_unavailable_and_other_venues_continue(tmp_path: Path) -> None:
    fetcher = _CoolingFetcher(BTC_ROUTES)
    ctx, store = _context(tmp_path, fetcher, ["BTC"])
    result = await CryptoDerivativesCollector().run(ctx)

    binance_calls = [c for c in fetcher.calls if c.startswith(BINANCE_BASE)]
    assert len(binance_calls) == 1  # one probe, then the cooldown skips the rest
    assert any("binance BTC premiumIndex" in n and "venue unavailable" in n for n in result.notes)
    assert store.latest_indicator("deriv.funding:BTC.binance") is None
    assert store.latest_indicator("deriv.funding:BTC.bybit") is not None
    assert store.latest_indicator("deriv.pc_oi:BTC.deribit") is not None
    assert store.latest_indicator("deriv.dvol:BTC.deribit") is not None
