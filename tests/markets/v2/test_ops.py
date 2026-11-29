"""v2 operations: /status dataset freshness, stale health pruning, explicit collector timeouts."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from awareness.markets.app import create_app
from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.config import MarketsSettings
from awareness.markets.health import HealthTracker
from awareness.markets.models import CorpEvent, EconEvent, IndicatorPoint, NewsItem, ProviderRef, Story
from awareness.markets.routes.status import DATASETS, verdict
from awareness.markets.scheduler import MarketsRunner
from awareness.markets.store import MarketsStore


def _settings(tmp_path: Path) -> MarketsSettings:
    return MarketsSettings(data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon")


def test_verdict_thresholds() -> None:
    news = next(d for d in DATASETS if d.name == "news")
    now = datetime(2026, 11, 29, 12, tzinfo=UTC)
    assert verdict(None, now, news) == "empty"
    assert verdict(now - timedelta(minutes=30), now, news) == "fresh"
    assert verdict(now - timedelta(hours=5), now, news) == "stale"
    assert verdict(now - timedelta(days=2), now, news) == "down"


def test_status_endpoint_reports_each_dataset(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = MarketsStore(settings.store_path)
    now = datetime.now(UTC)
    ref = ProviderRef(provider="mql5", fetched_at=now)
    store.upsert_econ_events(
        [EconEvent(id="e", country="US", title="CPI m/m", scheduled_at=now, sources=[ref], updated_at=now)]
    )
    store.upsert_corp_events(
        [CorpEvent(id="c", type="earnings", symbol="AAPL", company="Apple", date=date.today(),
                   sources=[ref], updated_at=now - timedelta(days=5))]
    )
    store.upsert_indicator_points(
        [IndicatorPoint(indicator="cboe.pc.total", ts=now - timedelta(hours=20), value=0.8, source=ref)]
    )
    store.close()
    with TestClient(create_app(settings, start_runner=False)) as client:
        body = client.get("/v1/markets/status").json()
    rows = {r["dataset"]: r for r in body["data"]}
    assert rows["econ"]["status"] == "fresh"
    assert rows["corp"]["status"] == "down"
    assert rows["news"]["status"] == "empty"
    assert rows["sentiment.market"]["status"] == "fresh"
    assert any(n.startswith("news: empty") for n in body["meta"]["notes"])
    assert "cooling_hosts" in body["meta"]


def test_prune_unknown_health_rows(tmp_path: Path) -> None:
    store = MarketsStore(tmp_path / "s.sqlite")
    tracker = HealthTracker(store)
    for provider in ("feed.cnbc.world", "feed.legacy.gone", "gnews.AAPL", "gnews.ZZZZ", "econ.mql5"):
        tracker.ok(provider, 1, 60)
    removed = tracker.prune_unknown(feed_ids={"cnbc.world"}, gnews_symbols={"AAPL"})
    assert sorted(removed) == ["feed.legacy.gone", "gnews.ZZZZ"]
    assert {h.provider for h in store.all_health()} == {"feed.cnbc.world", "gnews.AAPL", "econ.mql5"}


class _Slow:
    name = "slow.collector"
    interval_s = 60
    lock_group = None
    timeout_s = 0.05

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        await asyncio.sleep(1)
        return CollectorResult()


async def test_collector_timeout_is_recorded_with_a_reason(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = MarketsStore(tmp_path / "s.sqlite")
    ctx = CollectorContext(settings=settings, store=store, http=None, registry=None)  # type: ignore[arg-type]
    runner = MarketsRunner(ctx, [_Slow()], maintenance=False)
    with pytest.raises(TimeoutError):
        await runner.run_once("slow.collector")
    health = store.get_health("slow.collector")
    assert health is not None and "time limit" in (health.last_error or "")


def test_stories_window_follows_member_publication_not_rebuild_time(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = MarketsStore(settings.store_path)
    now = datetime.now(UTC)

    def item(iid: str, story: str, published: datetime) -> NewsItem:
        return NewsItem(id=iid, url=f"https://www.cnbc.com/{iid}", title=f"Headline {iid}", publisher_id="cnbc",
                        publisher_name="CNBC", publisher_domain="cnbc.com", publisher_tier=1, published_at=published,
                        first_seen_at=now, feed_id="cnbc.world", quality_label="standard", quality_score=70,
                        story_id=story)

    old, fresh = item("old", "s-old", now - timedelta(days=5)), item("new", "s-new", now - timedelta(hours=2))
    store.upsert_news([old, fresh])
    store.upsert_stories([  # both rows were just rebuilt (last_updated_at = now)
        Story(id=it.story_id, title=it.title, lead_item_id=it.id, item_ids=[it.id],
                                 publishers=["cnbc"], first_seen_at=now, last_updated_at=now,
                                 sources=[{"item_id": it.id, "publisher_id": "cnbc",
                                           "published_at": it.published_at.isoformat()}])
        for it in (old, fresh)
    ])
    store.close()
    with TestClient(create_app(settings, start_runner=False)) as client:
        body = client.get("/v1/markets/stories", params={"hours": 24}).json()
    assert [s["id"] for s in body["data"]] == ["s-new"]
    assert body["data"][0]["latest_published_at"].startswith(fresh.published_at.isoformat()[:16])
