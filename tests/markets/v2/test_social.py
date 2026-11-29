"""Social sentiment and Wikipedia attention (T16). No network: fixtures and a fake fetcher only."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import FetchError, FetchResult, HostCoolingDown
from awareness.markets.sentiment import social
from awareness.markets.sentiment.social import (
    StockTwitsCollector,
    TradestieCollector,
    WikipediaAttentionCollector,
    is_challenge,
    load_wiki_titles,
    parse_pageviews,
    parse_stocktwits,
    parse_tradestie,
    social_universe,
    stream_symbol,
    summarize_stocktwits,
)
from awareness.markets.store import MarketsStore

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "v2" / "social"
FETCHED = datetime(2026, 11, 29, 1, 5, tzinfo=UTC)
NOW = datetime(2026, 11, 29, 1, 5, tzinfo=UTC)


def _load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _result(
    url: str,
    payload: Any = None,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> FetchResult:
    if body is None:
        body = json.dumps(payload).encode() if payload is not None else b""
    hdrs = {"content-type": "application/json"} if headers is None else headers
    return FetchResult(url=url, status=status, content=body, headers=hdrs, fetched_at=FETCHED)


class FakeFetcher:
    """Routes ``(url, params)`` to a response, an exception, or a callable producing either."""

    def __init__(self, routes: dict[str, Any] | None = None, default: Any = None) -> None:
        self.routes = routes or {}
        self.default = default
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def get(self, url: str, **kw: Any) -> FetchResult:
        self.calls.append((url, kw))
        params = kw.get("params") or {}
        key = url if not params else f"{url}|{','.join(f'{k}={v}' for k, v in sorted(params.items()))}"
        handler = self.routes.get(key, self.routes.get(url, self.default))
        if handler is None:
            raise FetchError(url, 404, "no fake route")
        if callable(handler):
            handler = handler(url, params)
        if isinstance(handler, Exception):
            raise handler
        return handler


def _ctx(tmp_path: Path, http: FakeFetcher, watchlist: list[str] | None = None) -> CollectorContext:
    settings = MarketsSettings(data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon")
    store = MarketsStore(tmp_path / "m.sqlite")
    if watchlist is not None:
        store.set_watchlist(watchlist)
    return CollectorContext(settings=settings, store=store, http=http, registry=None, now=lambda: NOW)  # type: ignore[arg-type]


# ── tradestie ─────────────────────────────────────────────────────────────


def test_tradestie_fixture_maps_fields_and_day() -> None:
    rows = parse_tradestie(
        _load("tradestie_reddit_2026-11-26.json"),
        day=date(2026, 11, 26),
        fetched_at=FETCHED,
        url="https://tradestie.com/api/v1/apps/reddit?date=2026-11-26",
    )
    assert len(rows) == 50
    nvda = next(p for p in rows if p.indicator == "social.wsb:NVDA")
    assert nvda.ts == datetime(2026, 11, 26, tzinfo=UTC)
    assert nvda.value == pytest.approx(-0.011)
    assert nvda.label == "Bearish"
    assert nvda.meta == {"comments": 51, "sentiment": "Bearish"}
    assert nvda.source.provider == "sent.tradestie"
    assert nvda.source.fetched_at == FETCHED
    assert nvda.source.url.endswith("date=2026-11-26")


def test_tradestie_skips_bad_rows_and_keeps_first_duplicate() -> None:
    payload = [
        {"ticker": "aapl", "sentiment_score": 0.5, "sentiment": "Bullish", "no_of_comments": 3},
        {"ticker": "AAPL", "sentiment_score": 0.9, "sentiment": "Bullish", "no_of_comments": 9},
        {"ticker": "MSFT", "sentiment_score": None, "sentiment": "Bullish", "no_of_comments": 2},
        {"ticker": "TSLA", "sentiment_score": True, "sentiment": "Bearish", "no_of_comments": 2},
        {"ticker": "NAN", "sentiment_score": float("nan"), "sentiment": "Bearish", "no_of_comments": 2},
        {"ticker": "", "sentiment_score": 0.1},
        {"ticker": 42, "sentiment_score": 0.1},
        "not-a-dict",
        {"ticker": "BRK.B", "sentiment_score": -0.2, "sentiment": "Neutral", "no_of_comments": "x"},
    ]
    rows = parse_tradestie(payload, day=date(2026, 11, 26), fetched_at=FETCHED, url="u")
    assert [p.indicator for p in rows] == ["social.wsb:AAPL", "social.wsb:BRK-B"]
    assert rows[0].value == 0.5
    assert rows[0].meta == {"comments": 3, "sentiment": "Bullish"}
    assert rows[1].label is None and rows[1].meta == {}


def test_tradestie_rejects_non_list_payload() -> None:
    with pytest.raises(ValueError):
        parse_tradestie({"ticker": "AAPL"}, day=date(2026, 11, 26), fetched_at=FETCHED, url="u")


TRADESTIE_DAY28_FIXTURE = "tradestie_reddit_2026-11-28.json"


def _tradestie_http(overrides: dict[str, Any] | None = None, live: Any = None) -> FakeFetcher:
    """Live list = the captured live fixture (or ``live``); ?date=2026-11-28 = its dated fixture; other dates = 11-26."""
    live = live if live is not None else _load("tradestie_reddit_live.json")
    day28 = _load(TRADESTIE_DAY28_FIXTURE)
    hist = _load("tradestie_reddit_2026-11-26.json")
    overrides = overrides or {}

    def route(url: str, params: Any) -> Any:
        if not params:
            return _result(url, live)
        day = params["date"]
        if day in overrides:
            return overrides[day]
        return _result(url, day28 if day == "2026-11-28" else hist)

    return FakeFetcher(default=route)


def test_lists_agree_matches_only_the_real_list_day() -> None:
    live = _load("tradestie_reddit_live.json")
    assert social.lists_agree(live, _load(TRADESTIE_DAY28_FIXTURE))
    assert not social.lists_agree(live, _load("tradestie_reddit_2026-11-26.json"))
    assert not social.lists_agree(live, [])
    assert not social.lists_agree({"ticker": "AAPL"}, _load(TRADESTIE_DAY28_FIXTURE))


async def test_tradestie_collector_verifies_live_list_and_backfills_each_day_once(tmp_path: Path) -> None:
    http = _tradestie_http()
    ctx = _ctx(tmp_path, http)
    collector = TradestieCollector()
    collector.pace_s = 0
    result = await collector.run(ctx)
    # live list, then the previous day (verification), then days 2..30 of the backfill
    dated = [kw["params"]["date"] for _, kw in http.calls[1:]]
    assert len(dated) == social.TRADESTIE_BACKFILL_DAYS
    assert dated[0] == "2026-11-28" and dated[-1] == "2026-10-30"
    assert result.notes == []
    assert ctx.store.kv_get("social.tradestie.wsb.2026-11-28") is not None
    assert ctx.store.kv_get("social.tradestie.wsb.2026-10-30") is not None
    nvda = ctx.store.latest_indicator("social.wsb:NVDA")
    assert nvda is not None
    assert nvda.ts == datetime(2026, 11, 28, tzinfo=UTC)  # the live list is the 11-28 list, not 11-29
    assert nvda.value == pytest.approx(0.022)

    http.calls.clear()
    await collector.run(ctx)
    assert len(http.calls) == 2  # live list + the verification day only; completed days are not re-requested


async def test_tradestie_live_rows_not_stamped_when_day_does_not_match(tmp_path: Path) -> None:
    hist = _load("tradestie_reddit_2026-11-26.json")
    http = _tradestie_http(overrides={"2026-11-28": _result(f"{social.TRADESTIE_URL}?date=2026-11-28", hist)})
    ctx = _ctx(tmp_path, http)
    collector = TradestieCollector()
    collector.pace_s = 0
    result = await collector.run(ctx)
    assert any("live list does not match" in note for note in result.notes)
    nvda = ctx.store.latest_indicator("social.wsb:NVDA")
    assert nvda is not None and nvda.value == pytest.approx(
        -0.011
    )  # the dated 11-28 response, not the live rows


async def test_tradestie_partial_mismatch_keeps_dated_row_and_provenance(tmp_path: Path) -> None:
    """One ticker differs between the live and dated lists: the stored row must be the dated one, dated provenance."""
    day28 = _load(TRADESTIE_DAY28_FIXTURE)
    live = json.loads(
        json.dumps(_load("tradestie_reddit_live.json"))
    )  # deep copy, the fixture stays untouched
    ticker = day28[0]["ticker"]
    dated_score = day28[0]["sentiment_score"]
    live_row = next(r for r in live if r.get("ticker") == ticker)
    live_row["sentiment_score"] = dated_score + 0.5  # disagrees with the dated list, the rest still agree
    http = _tradestie_http(live=live)
    ctx = _ctx(tmp_path, http)
    collector = TradestieCollector()
    collector.pace_s = 0
    result = await collector.run(ctx)
    assert result.notes == []  # 49 of 50 rows agree, so the live list still counts as the 11-28 list
    point = ctx.store.latest_indicator(f"social.wsb:{ticker.upper()}")
    assert point is not None
    assert point.ts == datetime(2026, 11, 28, tzinfo=UTC)
    assert point.value == pytest.approx(dated_score)
    assert point.source.url == f"{social.TRADESTIE_URL}?date=2026-11-28"


async def test_tradestie_failing_day_is_given_up_after_three_attempts(tmp_path: Path) -> None:
    failing = FetchError(f"{social.TRADESTIE_URL}?date=2026-11-17", 500, "server error")
    http = _tradestie_http(overrides={"2026-11-17": failing})
    ctx = _ctx(tmp_path, http)
    collector = TradestieCollector()
    collector.pace_s = 0
    results = [await collector.run(ctx) for _ in range(3)]
    assert all(any("2026-11-17" in note for note in r.notes) for r in results)
    assert "given up" in " ".join(results[-1].notes)
    assert ctx.store.kv_get("social.tradestie.wsb.attempts.2026-11-17") == 3

    http.calls.clear()
    fourth = await collector.run(ctx)
    assert all(kw.get("params", {}).get("date") != "2026-11-17" for _, kw in http.calls)
    assert not any("2026-11-17" in note for note in fourth.notes)


async def test_tradestie_rate_limit_stops_backfill_without_counting_an_attempt(tmp_path: Path) -> None:
    limited = FetchError(f"{social.TRADESTIE_URL}?date=2026-11-25", 429, "Rate limit exceeded")
    http = _tradestie_http(overrides={"2026-11-25": limited})
    ctx = _ctx(tmp_path, http)
    collector = TradestieCollector()
    collector.pace_s = 0
    result = await collector.run(ctx)
    dated = [kw["params"]["date"] for _, kw in http.calls if kw.get("params")]
    assert dated == ["2026-11-28", "2026-11-27", "2026-11-26", "2026-11-25"]  # the backfill stops at the 429
    assert any("2026-11-25" in note for note in result.notes)
    assert ctx.store.kv_get("social.tradestie.wsb.2026-11-25") is None  # retried on the next run
    assert (
        ctx.store.kv_get("social.tradestie.wsb.attempts.2026-11-25") is None
    )  # a rate limit is not an attempt


async def test_tradestie_collector_fails_when_live_list_refused(tmp_path: Path) -> None:
    http = FakeFetcher(default=FetchError("https://tradestie.com/api/v1/apps/reddit", 503, "down"))
    with pytest.raises(FetchError):
        await TradestieCollector().run(_ctx(tmp_path, http))


# ── StockTwits: challenge handling ─────────────────────────────────────────


def test_stocktwits_challenge_fixture_is_refusal() -> None:
    body = (FIXTURES / "stocktwits_aapl_challenge_403.html").read_bytes()
    res = _result(
        "https://api.stocktwits.com/api/2/streams/symbol/AAPL.json",
        status=403,
        headers={"content-type": "text/html; charset=UTF-8", "cf-mitigated": "challenge"},
        body=body,
    )
    assert is_challenge(res)


def test_is_challenge_variants() -> None:
    url = "https://api.stocktwits.com/x"
    assert is_challenge(_result(url, status=403, headers={"content-type": "application/json"}, body=b"{}"))
    assert is_challenge(_result(url, status=429, headers={}, body=b""))
    assert is_challenge(_result(url, status=200, headers={"cf-mitigated": "challenge"}, body=b"{}"))
    html_200 = b"<html><title>Just a moment...</title></html>"
    assert is_challenge(_result(url, status=200, headers={"content-type": "text/html"}, body=html_200))
    assert not is_challenge(_result(url, {"messages": []}))
    assert not is_challenge(
        _result(url, status=200, headers={"content-type": "text/html"}, body=b"<p>ok</p>")
    )


# ── StockTwits: bull share math (schema-shape payloads built in the test, not provider data) ─


def _message(sentiment: str | None, created: str | None) -> dict[str, Any]:
    entities: dict[str, Any] = {}
    if sentiment is not None:
        entities["sentiment"] = {"basic": sentiment}
    return {"entities": entities, "created_at": created}


def test_bull_share_counts_only_sided_messages() -> None:
    messages = [
        _message("Bullish", "2026-11-29T00:00:00Z"),
        _message("Bullish", "2026-11-29T01:00:00Z"),
        _message("Bullish", "2026-11-29T02:00:00Z"),
        _message("Bearish", "2026-11-29T03:00:00Z"),
        _message("Bullish", "2026-11-29T04:00:00Z"),
        _message("Bearish", "2026-11-29T05:00:00Z"),
        _message(None, "2026-11-29T06:00:00Z"),
    ]
    summary = summarize_stocktwits({"messages": messages})
    assert summary.bullish == 4 and summary.bearish == 2
    assert summary.bull_share == pytest.approx(4 / 6, abs=1e-4)
    assert summary.messages == 7
    assert summary.window_hours == 6.0
    assert summary.rate_per_hour == pytest.approx(7 / 6, abs=1e-3)


def test_bull_share_none_below_five_sided_messages() -> None:
    messages = [_message("Bullish", None)] * 3 + [_message("Bearish", None)] * 1
    summary = summarize_stocktwits({"messages": messages})
    assert summary.bull_share is None
    assert parse_stocktwits({"messages": messages}, symbol="AAPL", fetched_at=FETCHED, url="u") == []


def test_stocktwits_window_is_thirty_most_recent_and_point_is_hour_floored() -> None:
    messages = [_message("Bullish", None)] * 20 + [_message("Bearish", None)] * 20
    rows = parse_stocktwits({"messages": messages}, symbol="BTC", fetched_at=FETCHED, url="u")
    assert len(rows) == 1
    point = rows[0]
    assert point.indicator == "social.stocktwits:BTC"
    assert point.value == pytest.approx(2 / 3, abs=1e-4)  # first 30 of 40: 20 bullish, 10 bearish
    assert point.ts == datetime(2026, 11, 29, 1, 0, tzinfo=UTC)
    assert point.meta["messages"] == 30
    assert point.meta["bullish"] == 20 and point.meta["bearish"] == 10
    assert point.meta["window_hours"] is None and point.meta["rate_per_hour"] is None


def test_stocktwits_rejects_malformed_payload() -> None:
    with pytest.raises(ValueError):
        summarize_stocktwits({"symbol": "AAPL"})


def test_stream_symbol_convention() -> None:
    assert stream_symbol("BTC") == "BTC.X"
    assert stream_symbol("AAPL") == "AAPL"


async def test_stocktwits_collector_stops_on_challenge_and_keeps_earlier_points(tmp_path: Path) -> None:
    good = {"messages": [_message("Bullish", None)] * 5 + [_message("Bearish", None)] * 5}
    challenge = FetchError("https://api.stocktwits.com/api/2/streams/symbol/MSFT.json", 403, "challenge")

    def stream(url: str, params: Any) -> Any:
        if "/AAPL.json" in url:
            return _result(url, good)
        return challenge

    http = FakeFetcher(default=stream)
    collector = StockTwitsCollector()
    collector.pace_s = 0
    ctx = _ctx(tmp_path, http, watchlist=["AAPL", "MSFT", "NVDA"])
    with pytest.raises(FetchError):
        await collector.run(ctx)
    urls = [url for url, _ in http.calls]
    assert len(urls) == 2  # NVDA never requested: the run stopped at the refusal
    stored = ctx.store.latest_indicator("social.stocktwits:AAPL")
    assert stored is not None and stored.value == pytest.approx(0.5)


async def test_stocktwits_collector_returned_challenge_result_stops_run(tmp_path: Path) -> None:
    body = (FIXTURES / "stocktwits_aapl_challenge_403.html").read_bytes()
    challenged = _result(
        "https://api.stocktwits.com/api/2/streams/symbol/AAPL.json",
        status=403,
        headers={"content-type": "text/html", "cf-mitigated": "challenge"},
        body=body,
    )
    http = FakeFetcher(default=challenged)
    collector = StockTwitsCollector()
    collector.pace_s = 0
    ctx = _ctx(tmp_path, http, watchlist=["AAPL", "MSFT"])
    with pytest.raises(FetchError):
        await collector.run(ctx)
    assert len(http.calls) == 1


async def test_stocktwits_collector_cooldown_stops_run(tmp_path: Path) -> None:
    until = FETCHED + timedelta(hours=6)
    http = FakeFetcher(
        default=HostCoolingDown("https://api.stocktwits.com/x", "api.stocktwits.com", until, "403")
    )
    collector = StockTwitsCollector()
    collector.pace_s = 0
    ctx = _ctx(tmp_path, http, watchlist=["AAPL", "MSFT"])
    with pytest.raises(FetchError):
        await collector.run(ctx)
    assert len(http.calls) == 1


async def test_stocktwits_collector_paces_and_caps_symbols(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(social.asyncio, "sleep", fake_sleep)
    http = FakeFetcher(default=lambda url, params: _result(url, {"messages": []}))
    collector = StockTwitsCollector()
    collector.pace_s = 2.0
    symbols = [f"S{i:02d}" for i in range(50)]
    ctx = _ctx(tmp_path, http, watchlist=symbols)
    result = await collector.run(ctx)
    assert len(http.calls) == social.STOCKTWITS_CAP
    assert sleeps == [2.0] * (social.STOCKTWITS_CAP - 1)
    assert result.items == 0
    assert all("/streams/symbol/" in url for url, _ in http.calls)


# ── Wikipedia attention ───────────────────────────────────────────────────


def test_pageviews_fixture_maps_days() -> None:
    rows = parse_pageviews(
        _load("wiki_pageviews_apple_daily.json"),
        symbol="AAPL",
        fetched_at=FETCHED,
        url="https://wikimedia.org/api/rest_v1/...",
    )
    assert len(rows) == 27
    first = rows[0]
    assert first.indicator == "attention.wiki:AAPL"
    assert first.ts == datetime(2026, 11, 1, tzinfo=UTC)
    assert first.value == 4538.0
    assert first.meta == {"article": "Apple_Inc."}
    assert first.source.provider == "sent.wiki_attention"


def test_pageviews_skips_malformed_rows() -> None:
    payload = {
        "items": [
            {"timestamp": "2026110100", "views": 10, "article": "X"},
            {"timestamp": "2026110100", "views": 99},  # duplicate day, first wins
            {"timestamp": "2026110200", "views": None},
            {"timestamp": "2026110300", "views": -1},
            {"timestamp": "2026110400", "views": True},
            {"timestamp": "bad", "views": 5},
            {"timestamp": "20261305aa", "views": 5},
            "junk",
        ]
    }
    rows = parse_pageviews(payload, symbol="AAPL", fetched_at=FETCHED, url="u")
    assert [(p.ts.day, p.value) for p in rows] == [(1, 10.0)]


def test_pageviews_rejects_missing_items() -> None:
    with pytest.raises(ValueError):
        parse_pageviews({"detail": "not found"}, symbol="AAPL", fetched_at=FETCHED, url="u")


def test_wiki_titles_mapping() -> None:
    titles = load_wiki_titles()
    assert titles["AAPL"] == "Apple_Inc."
    assert titles["BRK-B"] == "Berkshire_Hathaway"
    assert titles["SOL"] == "Solana_(blockchain_platform)"
    # ETFs map to their fund articles (verified pageviews: SPY ~100-240/day, QQQ ~180/day)
    assert titles["SPY"] == "SPDR_S&P_500_ETF_Trust" and titles["QQQ"] == "Invesco_QQQ"


def test_social_universe_filters_non_social_symbols() -> None:
    universe = social_universe(["aapl", "BRK-B", "THYAO.IS", "BTC-USD", "AAPL", "SPY"])
    assert universe == ["AAPL", "BRK-B", "SPY", "BTC", "ETH", "SOL"]


async def test_wiki_collector_backfills_120_days_then_recent(tmp_path: Path) -> None:
    payload = _load("wiki_pageviews_apple_daily.json")
    http = FakeFetcher(default=lambda url, params: _result(url, payload))
    ctx = _ctx(tmp_path, http, watchlist=["AAPL"])
    await WikipediaAttentionCollector().run(ctx)
    end = NOW.date() - timedelta(days=1)
    first_url = http.calls[0][0]
    assert first_url.endswith(f"/daily/{(end - timedelta(days=119)):%Y%m%d}/{end:%Y%m%d}")
    assert "/user/Apple_Inc./" in first_url
    assert ctx.store.latest_indicator("attention.wiki:AAPL") is not None

    # Second run: the last stored day is inside the recent window, so only a 7-day request is made.
    http.calls.clear()
    await WikipediaAttentionCollector().run(ctx)
    assert http.calls[0][0].endswith(f"/daily/{(end - timedelta(days=6)):%Y%m%d}/{end:%Y%m%d}")


async def test_wiki_collector_encodes_titles_with_punctuation(tmp_path: Path) -> None:
    http = FakeFetcher(default=lambda url, params: _result(url, {"items": []}))
    ctx = _ctx(tmp_path, http, watchlist=["TSLA", "AMZN"])
    result = await WikipediaAttentionCollector().run(ctx)
    urls = [url for url, _ in http.calls]
    assert any("/user/Tesla%2C_Inc./" in url for url in urls)
    assert any("/user/Amazon_%28company%29/" in url for url in urls)
    assert result.items == 0


async def test_wiki_collector_refusal_stops_run(tmp_path: Path) -> None:
    http = FakeFetcher(default=FetchError("https://wikimedia.org/x", 429, "slow down"))
    ctx = _ctx(tmp_path, http, watchlist=["AAPL", "MSFT"])
    with pytest.raises(FetchError):
        await WikipediaAttentionCollector().run(ctx)
    assert len(http.calls) == 1


async def test_wiki_collector_tolerates_one_missing_article(tmp_path: Path) -> None:
    payload = _load("wiki_pageviews_apple_daily.json")

    def route(url: str, params: Any) -> Any:
        if "/user/Microsoft/" in url:
            return FetchError(url, 404, "not found")
        return _result(url, payload)

    http = FakeFetcher(default=route)
    ctx = _ctx(tmp_path, http, watchlist=["AAPL", "MSFT"])
    result = await WikipediaAttentionCollector().run(ctx)
    # AAPL, BTC, ETH, SOL answered (crypto bases are always in the universe); MSFT was refused.
    assert result.items == 27 * 4
    assert any(note.startswith("MSFT:") for note in result.notes)
