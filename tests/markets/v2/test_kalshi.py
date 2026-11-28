"""T07: Kalshi market-implied macro expectations (parsers, ladder math, attach, collector, route).

Fixtures are real Kalshi payloads captured 2026-11-29 (tests/markets/fixtures/v2/kalshi). At capture time no
market in these series had a bid, an ask, a last price or volume, so pricing-dependent tests inject prices into a
deep copy of the real structure (``_priced``). Those injected numbers are test inputs, not provider data.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from awareness.markets.app import create_app
from awareness.markets.calendar import kalshi
from awareness.markets.calendar.kalshi import (
    SERIES,
    Expectation,
    KalshiExpectationsCollector,
    attach_market_implied,
    market_probability,
    market_volume,
    monotone_ladder,
    monotone_ladder_report,
    parse_events,
)
from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import FetchError, FetchResult
from awareness.markets.models import EconEvent, IndicatorPoint, ProviderRef
from awareness.markets.store import MarketsStore

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "v2" / "kalshi"
FETCHED = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
NOW = FETCHED


CLOSE = "2026-12-10T13:29:00Z"


def _km(ticker: str, strike: float, bid: int, ask: int, volume: int = 1) -> dict[str, Any]:
    return {
        "ticker": ticker,
        "strike_type": "greater",
        "floor_strike": strike,
        "yes_bid": bid,
        "yes_ask": ask,
        "last_price": None,
        "close_time": CLOSE,
        "volume": volume,
    }


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _spec(ticker: str):  # type: ignore[no-untyped-def]
    return next(s for s in SERIES if s.ticker == ticker)


def _priced(payload: dict[str, Any], *, volume: int = 50) -> dict[str, Any]:
    """Copy of a real payload with synthetic prices on the first ladder rungs (test input only)."""
    out = copy.deepcopy(payload)
    for event in out["events"]:
        for idx, market in enumerate(event["markets"]):
            for live_key in ("yes_bid_dollars", "yes_ask_dollars", "last_price_dollars", "volume_fp"):
                market.pop(live_key, None)  # the synthetic legacy-cents fields below are the only prices
            if market.get("strike_type") != "greater":
                continue
            target = max(2, 95 - idx * 6)  # non-increasing in strike: no ladder repair needed
            if idx % 2 == 0:
                market["yes_bid"] = target - 1  # mid of bid/ask is the target
                market["yes_ask"] = target + 1
            else:
                market["last_price"] = target  # no two-sided quote: last price is used
            market["volume"] = volume
    return out


class _FakeHttp:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    async def get(self, url: str, **kw: Any) -> FetchResult:
        self.calls.append(url)
        for key, value in self.responses.items():
            if key in url:
                if isinstance(value, Exception):
                    raise value
                body = json.dumps(value).encode("utf-8")
                return FetchResult(url=url, status=200, content=body, headers={}, fetched_at=FETCHED)
        raise FetchError(url, 404, "no canned response")


def _settings(tmp_path: Path) -> MarketsSettings:
    return MarketsSettings(data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon")


def _ctx(tmp_path: Path, http: Any) -> CollectorContext:
    return CollectorContext(
        settings=_settings(tmp_path),
        store=MarketsStore(tmp_path / "m.sqlite"),
        http=http,
        registry=None,  # type: ignore[arg-type]
        now=lambda: NOW,
    )


# ── series constants ─────────────────────────────────────────────────────


def test_series_constants_cover_required_releases() -> None:
    tickers = {s.ticker for s in SERIES}
    assert {"KXCPI", "KXCPIYOY", "KXCPICOREYOY", "KXPAYROLLS", "KXU3", "KXGDP", "KXFED"} <= tickers
    assert _spec("KXFED").kind == "fed_rate"
    assert _spec("KXPAYROLLS").unit == "K"
    assert _spec("KXPAYROLLS").strike_scale == pytest.approx(0.001)


@pytest.mark.parametrize(
    ("ticker", "title", "matches"),
    [
        ("KXCPI", "CPI m/m", True),
        ("KXCPI", "Consumer Price Index (m/m)", True),
        ("KXCPI", "Core CPI (m/m)", False),
        ("KXCPIYOY", "CPI (y/y)", True),
        ("KXCPIYOY", "CPI m/m", False),
        ("KXCPICOREYOY", "Core CPI (y/y)", True),
        ("KXCPICOREYOY", "Core CPI (m/m)", False),
        ("KXPAYROLLS", "Non-Farm Employment Change", True),
        ("KXPAYROLLS", "Nonfarm Payrolls", True),
        ("KXU3", "Unemployment Rate", True),
        ("KXGDP", "GDP Growth Rate QoQ Adv", True),
        ("KXGDP", "GDP Price Index", False),
        ("KXGDP", "GDP Price Index QoQ Adv", False),
        ("KXGDP", "Real GDP Deflator", False),
        ("KXGDP", "Nominal GDP Growth", False),
        ("KXFED", "Federal Funds Rate", True),
        ("KXFED", "FOMC Minutes", False),
        ("KXFED", "FOMC Member Williams Speaks", False),
    ],
)
def test_title_regexes(ticker: str, title: str, matches: bool) -> None:
    assert bool(_spec(ticker).title_pattern.search(title)) is matches


# ── pure ladder math ─────────────────────────────────────────────────────


def test_monotone_ladder_keeps_valid_ladder_untouched() -> None:
    pts = [{"strike": 0.1, "p_above": 0.9}, {"strike": 0.2, "p_above": 0.5}, {"strike": 0.3, "p_above": 0.1}]
    out, repaired = monotone_ladder_report(pts)
    assert repaired is False
    assert [p["p_above"] for p in out] == [0.9, 0.5, 0.1]


def test_monotone_ladder_repairs_violation_with_pava() -> None:
    pts = [{"strike": 0.1, "p_above": 0.4}, {"strike": 0.2, "p_above": 0.6}, {"strike": 0.3, "p_above": 0.2}]
    out, repaired = monotone_ladder_report(pts)
    assert repaired is True
    values = [p["p_above"] for p in out]
    assert values == sorted(values, reverse=True)
    assert values[0] == pytest.approx(0.5) and values[1] == pytest.approx(0.5)
    assert values[2] == pytest.approx(0.2)
    assert monotone_ladder(pts) == out


def test_parse_events_prices_ladder_median_and_expected_on_cpi() -> None:
    spec = _spec("KXCPI")
    payload = _priced(_load("kxcpi_events"))
    url = "https://api.elections.kalshi.com/trade-api/v2/events?series_ticker=KXCPI"
    notes: list[str] = []
    rows = parse_events(payload, series_spec=spec, fetched_at=FETCHED, url=url, notes=notes)
    assert [r.event_ticker for r in rows] == ["KXCPI-26NOV", "KXCPI-26DEC"]
    first = rows[0]
    assert first.provider == "kalshi" and first.series == "KXCPI" and first.unit == "%"
    assert first.close_time == datetime(2026, 12, 10, 13, 29, tzinfo=UTC)
    assert first.url == url and first.volume == 50 * 9
    strikes = [p["strike"] for p in first.ladder]
    assert strikes == sorted(strikes)
    probs = [p["p_above"] for p in first.ladder]
    assert probs == sorted(probs, reverse=True)
    assert all(0.0 <= p <= 1.0 for p in probs)
    assert first.median is not None and strikes[0] <= first.median <= strikes[-1]
    assert first.expected is not None
    assert notes == []


def test_expected_matches_survival_function_hand_computation() -> None:
    # three rungs: S(0.0)=0.8, S(1.0)=0.4, S(2.0)=0.1 -> masses: below 0.2@0.0, (0,1]:0.4@1.0 midpoint 0.5,
    # (1,2]:0.3 midpoint 1.5, above 0.1@2.0
    market = [_km("A", 0.0, 79, 81), _km("B", 1.0, 39, 41), _km("C", 2.0, 9, 11)]
    payload = {"events": [{"event_ticker": "T-1", "title": "t", "markets": market}]}
    rows = parse_events(payload, series_spec=_spec("KXU3"), fetched_at=FETCHED, url="u", notes=[])
    assert len(rows) == 1
    expected = 0.2 * 0.0 + 0.4 * 0.5 + 0.3 * 1.5 + 0.1 * 2.0
    assert rows[0].expected == pytest.approx(expected / 1.0)
    # S crosses 0.5 between 0.0 (0.8) and 1.0 (0.4): 0.0 + (0.8-0.5)*(1.0-0.0)/(0.8-0.4)
    assert rows[0].median == pytest.approx(0.75)


def test_median_none_when_ladder_does_not_cross_half() -> None:
    market = [_km("A", 3.0, 9, 11), _km("B", 4.0, 4, 6)]
    payload = {"events": [{"event_ticker": "T-2", "title": "t", "markets": market}]}
    rows = parse_events(payload, series_spec=_spec("KXU3"), fetched_at=FETCHED, url="u", notes=[])
    assert rows[0].median is None
    assert rows[0].expected is not None


def test_payrolls_strikes_scaled_to_thousands() -> None:
    payload = _priced(_load("kxpayrolls_events"))
    rows = parse_events(payload, series_spec=_spec("KXPAYROLLS"), fetched_at=FETCHED, url="u", notes=[])
    assert rows
    assert rows[0].ladder[0]["strike"] == pytest.approx(-100.0)
    assert rows[0].unit == "K"


def test_unpriced_or_zero_volume_events_are_skipped_with_note() -> None:
    payload = copy.deepcopy(_load("kxcpi_events"))
    for event in payload["events"]:
        for market in event["markets"]:
            market["volume_fp"] = "0.00"  # a freshly listed event: nothing traded yet
            market.pop("volume", None)
    notes: list[str] = []
    rows = parse_events(payload, series_spec=_spec("KXCPI"), fetched_at=FETCHED, url="u", notes=notes)
    assert rows == []
    assert len(notes) == 2 and all("no volume" in n for n in notes)


def test_fewer_than_two_priced_markets_skipped() -> None:
    payload = _priced(_load("kxcpi_events"))
    for market in payload["events"][0]["markets"][1:]:
        market["yes_bid"] = market["yes_ask"] = market["last_price"] = None
    notes: list[str] = []
    rows = parse_events(payload, series_spec=_spec("KXCPI"), fetched_at=FETCHED, url="u", notes=notes)
    assert [r.event_ticker for r in rows] == ["KXCPI-26DEC"]
    assert any("KXCPI-26NOV" in n and "fewer than 2" in n for n in notes)


def test_mid_price_preferred_over_last_price_and_missing_price_handled() -> None:
    assert kalshi.market_probability({"yes_bid": 40, "yes_ask": 50, "last_price": 90}) == pytest.approx(0.45)
    assert kalshi.market_probability({"yes_bid": 0, "yes_ask": 50, "last_price": 30}) == pytest.approx(0.30)
    assert kalshi.market_probability({"yes_bid": None, "yes_ask": None, "last_price": None}) is None


def _good_markets() -> list[dict[str, Any]]:
    return [_km("A", 0.0, 79, 81), _km("B", 1.0, 39, 41)]


def _event_payload(markets: list[Any], **overrides: Any) -> dict[str, Any]:
    event: dict[str, Any] = {"event_ticker": "T-EDGE", "title": "edge", "markets": markets}
    event.update(overrides)
    return {"events": [event]}


def _with_field(market: dict[str, Any], **fields: Any) -> dict[str, Any]:
    out = dict(market)
    out.update(fields)
    return out


def _drop_field(market: dict[str, Any], field: str) -> dict[str, Any]:
    out = dict(market)
    out.pop(field)
    return out


@pytest.mark.parametrize(
    ("payload", "expected_rows", "note_fragment"),
    [
        pytest.param(
            _event_payload([_with_field(m, close_time="") for m in _good_markets()]),
            0,
            "no close time",
            id="blank-close-time-all",
        ),
        pytest.param(
            _event_payload([_with_field(m, close_time="2026-13-99T99:00:00Z") for m in _good_markets()]),
            0,
            "no close time",
            id="non-iso-close-time-all",
        ),
        pytest.param(
            _event_payload([_with_field(_good_markets()[0], close_time=""), _good_markets()[1]]),
            1,
            None,
            id="blank-close-time-one-market",
        ),
        pytest.param(
            _event_payload(["junk", *_good_markets()]),
            1,
            None,
            id="string-entry-in-markets",
        ),
        pytest.param(
            _event_payload([_drop_field(_good_markets()[0], "floor_strike"), _good_markets()[1]]),
            0,
            "fewer than 2 priced markets",
            id="missing-floor-strike-leaves-one",
        ),
        pytest.param(
            _event_payload(
                [
                    _drop_field(_good_markets()[0], "floor_strike"),
                    _good_markets()[1],
                    _km("C", 2.0, 9, 11),
                ]
            ),
            1,
            None,
            id="missing-floor-strike-one-of-three",
        ),
        pytest.param(
            _event_payload([_with_field(m, volume="abc") for m in _good_markets()]),
            0,
            "no volume",
            id="non-numeric-volume-all",
        ),
        pytest.param(
            _event_payload(
                [_with_field(_km("A", 0.0, 79, 81), volume="abc"), *_good_markets()[1:], _km("C", 2.0, 9, 11)]
            ),
            1,
            None,
            id="non-numeric-volume-one-market",
        ),
        pytest.param(
            _event_payload(_good_markets(), event_ticker=None),
            0,
            "without ticker",
            id="missing-event-ticker",
        ),
        pytest.param(
            {"events": ["junk", None, 42, _event_payload(_good_markets())["events"][0]]},
            1,
            None,
            id="non-mapping-events",
        ),
    ],
)
def test_malformed_rows_are_skipped_without_exceptions(
    payload: dict[str, Any], expected_rows: int, note_fragment: str | None
) -> None:
    notes: list[str] = []
    rows = parse_events(payload, series_spec=_spec("KXU3"), fetched_at=FETCHED, url="u", notes=notes)
    assert len(rows) == expected_rows
    if note_fragment is not None:
        assert any(note_fragment in n for n in notes), notes


def test_non_numeric_volume_on_one_market_does_not_count_toward_volume() -> None:
    payload = _event_payload(
        [_with_field(_km("A", 0.0, 79, 81), volume="abc"), _km("B", 1.0, 39, 41, volume=2)]
    )
    rows = parse_events(payload, series_spec=_spec("KXU3"), fetched_at=FETCHED, url="u", notes=[])
    assert len(rows) == 1
    assert rows[0].volume == 2


def test_blank_close_time_on_one_market_uses_remaining_close() -> None:
    markets = [_with_field(_good_markets()[0], close_time=""), _good_markets()[1]]
    rows = parse_events(
        _event_payload(markets), series_spec=_spec("KXU3"), fetched_at=FETCHED, url="u", notes=[]
    )
    assert rows[0].close_time == datetime(2026, 12, 10, 13, 29, tzinfo=UTC)


def test_fed_rate_outcomes_and_most_likely() -> None:
    payload = _priced(_load("kxfed_events"))
    rows = parse_events(payload, series_spec=_spec("KXFED"), fetched_at=FETCHED, url="u", notes=[])
    assert rows
    first = rows[0]
    assert first.most_likely is not None
    buckets = first.ladder
    assert all({"low", "high", "p"} <= set(b) for b in buckets)
    interior = [b for b in buckets if b["low"] is not None and b["high"] is not None]
    total = sum(b["p"] for b in interior)
    assert first.expected == pytest.approx(sum(b["p"] * b["high"] for b in interior) / total)


# ── storage / attach ─────────────────────────────────────────────────────


def _econ(event_id: str, title: str, when: datetime, country: str = "US") -> EconEvent:
    return EconEvent(
        id=event_id,
        country=country,
        title=title,
        scheduled_at=when,
        sources=[ProviderRef(provider="econ.nasdaq", fetched_at=FETCHED)],
    )


def _expectation(series: str, event_ticker: str, close: datetime, median: float | None = 0.3) -> Expectation:
    return Expectation(
        provider="kalshi",
        series=series,
        event_ticker=event_ticker,
        title=f"{series} title",
        close_time=close,
        unit="%",
        ladder=[],
        expected=0.31,
        median=median,
        url="https://api.elections.kalshi.com/x",
        volume=10,
        fetched_at=FETCHED,
    )


def test_attach_matches_inside_window_and_skips_outside(tmp_path: Path) -> None:
    store = MarketsStore(tmp_path / "s.sqlite")
    close = datetime(2026, 12, 10, 13, 29, tzinfo=UTC)
    store.upsert_econ_events(
        [
            _econ("in", "CPI m/m", datetime(2026, 12, 10, 13, 30, tzinfo=UTC)),  # inside
            _econ("edge_before", "CPI m/m", close - timedelta(days=4)),  # window edge, inclusive
            _econ("too_early", "CPI m/m", close - timedelta(days=5)),  # outside
            _econ("too_late", "CPI m/m", close + timedelta(days=2)),  # outside
            _econ("wrong_title", "Core CPI m/m", datetime(2026, 12, 10, 13, 30, tzinfo=UTC)),
            _econ("not_us", "CPI m/m", datetime(2026, 12, 10, 13, 30, tzinfo=UTC), country="DE"),
        ]
    )
    matched = attach_market_implied(store, [_expectation("KXCPI", "KXCPI-26NOV", close)])
    assert matched == 2
    got = {
        e.id: e
        for e in store.query_econ(datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 31, tzinfo=UTC))
    }
    assert got["in"].market_implied is not None
    assert got["in"].market_implied["event_ticker"] == "KXCPI-26NOV"
    assert got["in"].market_implied["median"] == pytest.approx(0.3)
    assert got["edge_before"].market_implied is not None
    assert got["too_early"].market_implied is None
    assert got["too_late"].market_implied is None
    assert got["wrong_title"].market_implied is None
    assert got["not_us"].market_implied is None


def test_attach_prefers_nearest_expectation_when_windows_overlap(tmp_path: Path) -> None:
    store = MarketsStore(tmp_path / "s.sqlite")
    store.upsert_econ_events([_econ("e", "CPI m/m", datetime(2027, 1, 13, 12, 0, tzinfo=UTC))])
    # both windows contain the release: far closes 2027-01-12 13:29, near closes 2027-01-13 13:29
    far = _expectation("KXCPI", "KXCPI-26NOV", datetime(2027, 1, 12, 13, 29, tzinfo=UTC), median=0.1)
    near = _expectation("KXCPI", "KXCPI-26DEC", datetime(2027, 1, 13, 13, 29, tzinfo=UTC), median=0.9)
    assert attach_market_implied(store, [far, near]) == 1
    ev = store.query_econ(datetime(2027, 1, 1, tzinfo=UTC), datetime(2027, 2, 1, tzinfo=UTC))[0]
    assert ev.market_implied is not None and ev.market_implied["event_ticker"] == "KXCPI-26DEC"
    assert ev.title == "CPI m/m"


def test_attach_gdp_growth_does_not_attach_to_gdp_price_index(tmp_path: Path) -> None:
    store = MarketsStore(tmp_path / "s.sqlite")
    close = datetime(2026, 12, 23, 13, 30, tzinfo=UTC)
    store.upsert_econ_events(
        [
            _econ("growth", "GDP Growth Rate QoQ Adv", datetime(2026, 12, 23, 13, 30, tzinfo=UTC)),
            _econ("price", "GDP Price Index", datetime(2026, 12, 23, 13, 30, tzinfo=UTC)),
        ]
    )
    matched = attach_market_implied(store, [_expectation("KXGDP", "KXGDP-26Q4", close)])
    assert matched == 1
    got = {
        e.id: e
        for e in store.query_econ(datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 31, tzinfo=UTC))
    }
    assert got["growth"].market_implied is not None
    assert got["growth"].market_implied["event_ticker"] == "KXGDP-26Q4"
    assert got["price"].market_implied is None


# ── collector ────────────────────────────────────────────────────────────


async def test_collector_stores_points_and_attaches(tmp_path: Path) -> None:
    cpi = _priced(_load("kxcpi_events"))
    responses = {"series_ticker=KXCPI&": cpi}
    http = _FakeHttp(responses)
    ctx = _ctx(tmp_path, http)
    ctx.store.upsert_econ_events([_econ("cpi-nov", "CPI m/m", datetime(2026, 12, 10, 13, 30, tzinfo=UTC))])
    result = await KalshiExpectationsCollector().run(ctx)
    assert result.items == 2
    points = ctx.store.latest_by_prefix("kalshi:")
    assert {p.indicator for p in points} == {"kalshi:KXCPI-26NOV", "kalshi:KXCPI-26DEC"}
    point = next(p for p in points if p.indicator == "kalshi:KXCPI-26NOV")
    assert point.ts == FETCHED.replace(second=0, microsecond=0)
    assert point.meta["series"] == "KXCPI"
    assert point.source.provider == "kalshi"
    ev = ctx.store.query_econ(datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 31, tzinfo=UTC))[0]
    assert ev.market_implied is not None
    assert any("matched 1" in n for n in result.notes)


async def test_collector_one_series_failing_is_note_not_error(tmp_path: Path) -> None:
    # Keys carry the exact query fragment so "KXCPI" never matches KXCPIYOY / KXCPICOREYOY.
    responses: dict[str, Any] = {f"series_ticker={spec.ticker}&": {"events": []} for spec in SERIES}
    responses["series_ticker=KXCPI&"] = _priced(_load("kxcpi_events"))
    responses["series_ticker=KXPAYROLLS&"] = FetchError("u", 500, "boom")
    ctx = _ctx(tmp_path, _FakeHttp(responses))
    result = await KalshiExpectationsCollector().run(ctx)
    assert result.items == 2
    assert {p.indicator for p in ctx.store.latest_by_prefix("kalshi:")} == {
        "kalshi:KXCPI-26NOV",
        "kalshi:KXCPI-26DEC",
    }
    assert "KXPAYROLLS: fetch failed (500 u: boom)" in result.notes
    assert f"1 of {len(SERIES)} series failed" in result.notes


async def test_collector_non_mapping_payload_is_note_not_error(tmp_path: Path) -> None:
    responses: dict[str, Any] = {f"series_ticker={spec.ticker}&": {"events": []} for spec in SERIES}
    responses["series_ticker=KXU3&"] = ["not", "a", "mapping"]
    ctx = _ctx(tmp_path, _FakeHttp(responses))
    result = await KalshiExpectationsCollector().run(ctx)
    assert result.items == 0
    assert "KXU3: unexpected payload shape" in result.notes
    assert f"1 of {len(SERIES)} series failed" in result.notes


async def test_collector_all_series_failing_raises(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, _FakeHttp({}))
    with pytest.raises(FetchError):
        await KalshiExpectationsCollector().run(ctx)


async def test_collector_one_request_per_series_with_bot_profile(tmp_path: Path) -> None:
    http = _FakeHttp({})
    ctx = _ctx(tmp_path, http)
    with pytest.raises(FetchError):
        await KalshiExpectationsCollector().run(ctx)
    assert len(http.calls) == len(SERIES)
    assert all("with_nested_markets=true" in c and "status=open" in c for c in http.calls)


def test_collector_registration_metadata() -> None:
    collector = KalshiExpectationsCollector()
    assert collector.name == "econ.kalshi"
    assert collector.interval_s == 1800
    assert collector.lock_group is None


# ── route ────────────────────────────────────────────────────────────────


def test_route_returns_open_expectations_filtered_by_series(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = MarketsStore(settings.store_path)
    # create_app's clock is wall-clock UTC (api.now()), so the open/closed split must be relative to real time.
    wall_now = datetime.now(UTC)
    future = (wall_now + timedelta(days=5)).replace(microsecond=0)
    past = wall_now - timedelta(days=1)
    cpi = _expectation("KXCPI", "KXCPI-26NOV", future, median=0.3)
    old = _expectation("KXCPI", "KXCPI-OLD", past, median=0.1)
    payrolls = _expectation("KXPAYROLLS", "KXPAYROLLS-26NOV", future, median=None)
    points = []
    for e in (cpi, old, payrolls):
        value = e.median if e.median is not None else e.expected
        points.append(
            IndicatorPoint(
                indicator=f"kalshi:{e.event_ticker}",
                ts=FETCHED.replace(second=0, microsecond=0),
                value=value,
                meta=kalshi.expectation_to_dict(e),
                source=ProviderRef(provider="kalshi", url=e.url, fetched_at=FETCHED),
            )
        )
    store.upsert_indicator_points(points)
    store.close()

    app = create_app(settings, start_runner=False)
    client = TestClient(app)
    res = client.get("/v1/markets/calendar/expectations", params={"series": "KXCPI"})
    assert res.status_code == 200
    body = res.json()
    tickers = [row["event_ticker"] for row in body["data"]]
    assert tickers == ["KXCPI-26NOV"]
    assert body["data"][0]["median"] == pytest.approx(0.3)
    assert "econ.kalshi" in [p["provider"] for p in body["meta"]["providers"]]

    everything = client.get("/v1/markets/calendar/expectations").json()
    assert {row["event_ticker"] for row in everything["data"]} == {"KXCPI-26NOV", "KXPAYROLLS-26NOV"}


def test_route_empty_store_returns_note(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    MarketsStore(settings.store_path).close()
    client = TestClient(create_app(settings, start_runner=False))
    body = client.get("/v1/markets/calendar/expectations").json()
    assert body["data"] == []
    assert body["meta"]["notes"]


def test_expectation_round_trip_dict() -> None:
    e = _expectation("KXCPI", "KXCPI-26NOV", datetime(2026, 12, 10, 13, 29, tzinfo=UTC))
    d = kalshi.expectation_to_dict(e)
    assert d["close_time"] == "2026-12-10T13:29:00+00:00"
    json.dumps(d)  # JSON-able


def test_unmodified_real_fixtures_price_from_dollar_fields() -> None:
    """The live API quotes *_dollars decimal strings and volume_fp; the parser must read them as-is."""
    out = parse_events(
        _load("kxcpi_events"),
        series_spec=_spec("KXCPI"),
        fetched_at=datetime(2026, 11, 29, tzinfo=UTC),
        url="u",
    )
    nov = {e.event_ticker: e for e in out}["KXCPI-26NOV"]
    assert nov.volume and nov.volume > 100_000
    assert len(nov.ladder) >= 5 and all(0.0 <= p["p_above"] <= 1.0 for p in nov.ladder)
    assert nov.median is not None and -1.0 < nov.median < 1.0
    assert nov.expected is not None


def test_price_helpers_accept_dollar_strings_and_legacy_cents() -> None:
    assert market_probability({"yes_bid_dollars": "0.96", "yes_ask_dollars": "0.97"}) == pytest.approx(0.965)
    assert market_probability({"last_price_dollars": "0.40"}) == pytest.approx(0.40)
    assert market_probability({"yes_bid": 50, "yes_ask": 52}) == pytest.approx(0.51)
    assert market_probability({"yes_bid_dollars": "0", "yes_ask_dollars": "0"}) is None
    assert market_volume({"volume_fp": "60593.14"}) == pytest.approx(60593.14)
    assert market_volume({"volume": 10}) == 10.0
