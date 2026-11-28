"""v2 sentiment: symbol normalisation, stats, composite regime, symbol card, routes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from awareness.markets.app import create_app
from awareness.markets.config import MarketsSettings
from awareness.markets.models import EntityRef, IndicatorPoint, NewsItem, ProviderRef, SentimentScore
from awareness.markets.sentiment.composite import Component, composite, label_for
from awareness.markets.sentiment.stats import percentile_rank, robust_z
from awareness.markets.sentiment.symbol_card import symbol_card
from awareness.markets.sentiment.symbols import canonical_symbol, crypto_base, symbol_variants
from awareness.markets.store import MarketsStore

NOW = datetime.now(UTC).replace(microsecond=0)


def _pt(indicator: str, ts: datetime, value: float, **meta: object) -> IndicatorPoint:
    return IndicatorPoint(indicator=indicator, ts=ts, value=value, meta=dict(meta),
                          source=ProviderRef(provider="test", fetched_at=ts))


def test_symbol_normalisation() -> None:
    assert canonical_symbol("thyao") == "THYAO.IS"
    assert symbol_variants("THYAO") == ["THYAO.IS", "THYAO"]
    assert symbol_variants("THYAO.IS")[:2] == ["THYAO.IS", "THYAO"]
    assert canonical_symbol("BRK.B") == "BRK-B"
    assert crypto_base("BTCUSDT") == "BTC" and canonical_symbol("btc-usd") == "BTC"
    assert canonical_symbol("AAPL") == "AAPL"


def test_stats() -> None:
    history = list(range(100))
    assert percentile_rank(50, history) == 50.5
    assert percentile_rank(1, [1, 2]) is None
    z = robust_z(150, [float(x) for x in history])
    assert z is not None and z > 2
    assert label_for(10) == "extreme fear" and label_for(55) == "neutral" and label_for(90) == "extreme greed"


def test_composite_uses_only_fresh_components(tmp_path: Path) -> None:
    store = MarketsStore(tmp_path / "s.sqlite")
    pts = [_pt("a", NOW - timedelta(days=i), float(i)) for i in range(60)]  # latest value 0 = lowest
    pts += [_pt("b", NOW - timedelta(days=30 + i), float(i)) for i in range(60)]  # stale
    store.upsert_indicator_points(pts)
    comps = (
        Component("a", "A", "a", -1, timedelta(days=2), "p"),
        Component("b", "B", "b", +1, timedelta(days=2), "p"),
        Component("c", "C", "c", +1, timedelta(days=2), "p"),
    )
    out = composite(store, comps, NOW)
    rows = {r["key"]: r for r in out["components"]}
    assert rows["a"]["used"] and rows["a"]["score"] > 95  # low value of a fear gauge = greed
    assert not rows["b"]["used"] and rows["b"]["reason"].startswith("stale")
    assert not rows["c"]["used"] and rows["c"]["reason"] == "no data collected"
    assert out["components_used"] == 1 and out["score"] == rows["a"]["score"]


def _news(nid: str, symbol: str, score: float, *, entity: bool) -> NewsItem:
    sent = SentimentScore(label="positive" if score > 0 else "negative", score=score, confidence=0.9, model="t")
    return NewsItem(
        id=nid, url=f"https://x.test/{nid}", title=f"{symbol} headline {nid}", publisher_id="cnbc", publisher_name="CNBC",
        publisher_domain="cnbc.com", publisher_tier=2, published_at=NOW - timedelta(hours=3), first_seen_at=NOW,
        feed_id="f", symbols=[symbol], quality_label="standard", quality_score=70.0, sentiment=sent,
        entities=[EntityRef(type="equity", id=symbol, name=symbol, confidence=0.9, salience=1.0)],
        entity_sentiment={symbol: sent} if entity else {},
    )


def test_symbol_card_bist_variants_and_item_fallback(tmp_path: Path) -> None:
    store = MarketsStore(tmp_path / "s.sqlite")
    store.upsert_news([_news("n1", "THYAO.IS", 0.6, entity=True), _news("n2", "THYAO", -0.2, entity=False),
                       _news("n3", "THYAO.IS", 0.4, entity=False)])
    store.upsert_indicator_points([_pt("social.wsb:THYAO.IS", NOW - timedelta(hours=2), 0.1, comments=12)])
    card = symbol_card(store, "THYAO", NOW)
    assert card["symbol"] == "THYAO.IS"
    news = card["sections"]["news"]
    assert news["available"] and news["count"] == 3
    assert card["sections"]["social"]["wsb"]["comments"] == 12
    assert "news" in card["composite"]["used"]
    assert card["sections"]["short_volume"]["available"] is False


def test_routes_regime_positioning_symbol_and_entity(tmp_path: Path) -> None:
    settings = MarketsSettings(data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon")
    store = MarketsStore(settings.store_path)
    store.upsert_news([_news("n1", "THYAO.IS", 0.6, entity=True), _news("n2", "THYAO.IS", 0.2, entity=False)])
    store.upsert_indicator_points(
        [_pt("cboe.pc.equity", NOW - timedelta(days=i), 0.5 + i / 100) for i in range(40)]
        + [_pt("cot.ES.net", NOW - timedelta(days=7 * i), 1000.0 + i, group="leveraged_funds", report="tff") for i in range(30)]
        + [_pt("finra.shvol:AAPL", NOW - timedelta(days=i), 0.4 + (i % 5) / 100) for i in range(30)]
    )
    store.set_watchlist(["AAPL", "THYAO.IS"])
    store.close()
    with TestClient(create_app(settings, start_runner=False)) as client:
        reg = client.get("/v1/markets/sentiment/regime").json()["data"]
        pos = client.get("/v1/markets/sentiment/positioning").json()["data"]
        card = client.get("/v1/markets/sentiment/symbol/thyao").json()["data"]
        ent_a = client.get("/v1/markets/sentiment/entity/THYAO").json()["data"]
        ent_b = client.get("/v1/markets/sentiment/entity/THYAO.IS").json()["data"]
        social = client.get("/v1/markets/sentiment/social").json()["data"]
    assert any(c["key"] == "pc_equity" and c["used"] for c in reg["market"]["components"])
    assert pos["cot"][0]["market"] == "ES" and pos["short_volume"][0]["symbol"] == "AAPL"
    assert card["symbol"] == "THYAO.IS" and card["sections"]["news"]["count"] == 2
    assert ent_a["count"] == ent_b["count"] == 2
    assert "symbols" in social
