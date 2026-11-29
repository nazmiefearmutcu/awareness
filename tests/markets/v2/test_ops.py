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


def test_quality_gate_counts_labels_and_reason_keys(tmp_path: Path) -> None:
    from awareness.markets.routes.gate import reason_keys  # noqa: PLC0415

    assert reason_keys(["tier2:+38", "learned_offtopic:0.91", "premium_cap", "duplicate_of:abc", "relevance:+19"]) == [
        "learned_offtopic", "premium_cap", "duplicate_of"]
    settings = _settings(tmp_path)
    store = MarketsStore(settings.store_path)
    now = datetime.now(UTC)

    def item(iid: str, label: str, reasons: list[str], hours_ago: float = 1) -> NewsItem:
        return NewsItem(id=iid, url=f"https://www.cnbc.com/{iid}", title=f"Headline {iid}", publisher_id="cnbc",
                        publisher_name="CNBC", publisher_domain="cnbc.com", publisher_tier=1,
                        published_at=now - timedelta(hours=hours_ago), first_seen_at=now, feed_id="cnbc.world",
                        quality_label=label, quality_reasons=reasons)  # type: ignore[arg-type]

    store.upsert_news([
        item("a", "standard", ["tier1:+45"]),
        item("b", "low", ["tier1:+45", "substance:headline"]),
        item("c", "rejected", ["learned_offtopic:0.93"]),
        item("d", "rejected", ["duplicate_of:a", "learned_offtopic:0.88"]),
        item("old", "rejected", ["learned_offtopic:0.99"], hours_ago=40),
    ])
    store.close()
    with TestClient(create_app(settings, start_runner=False)) as client:
        body = client.get("/v1/markets/quality/gate", params={"hours": 24}).json()["data"]
    assert body["total"] == 4
    assert body["by_label"] == {"premium": 0, "standard": 1, "low": 1, "rejected": 2}
    assert body["reasons"][0] == {"key": "learned_offtopic", "count": 2}
    assert {"key": "substance", "count": 1} in body["reasons"] and {"key": "duplicate_of", "count": 1} in body["reasons"]


def test_corporate_cap_is_announced_and_filings_keep_the_newest(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = MarketsStore(settings.store_path)
    today = date.today()
    ref = ProviderRef(provider="corp.kap", fetched_at=datetime.now(UTC))
    store.upsert_corp_events([
        CorpEvent(id=f"f{i}", type="filing", symbol="THYAO.IS", company="THY", date=today - timedelta(days=i),
                  sources=[ref]) for i in range(5)
    ])
    newest = store.query_corp(today - timedelta(days=10), today, types=["filing"], limit=2, newest_first=True)
    assert [e.id for e in newest] == ["f0", "f1"]
    store.close()
    with TestClient(create_app(settings, start_runner=False)) as client:
        body = client.get("/v1/markets/calendar/corporate", params={
            "from": (today - timedelta(days=10)).isoformat(), "to": today.isoformat(), "types": "filing", "limit": 3,
        }).json()
    assert len(body["data"]) == 3 and any(n.startswith("capped at 3 rows") for n in body["meta"]["notes"])


def test_rows_carry_the_story_independent_source_count_and_single_story_route(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = MarketsStore(settings.store_path)
    now = datetime.now(UTC)

    def item(iid: str, pub: str, hours_ago: float, label: str = "standard") -> NewsItem:
        return NewsItem(id=iid, url=f"https://{pub}.example/{iid}", title=f"Story headline {iid}", publisher_id=pub,
                        publisher_name=pub.upper(), publisher_domain=f"{pub}.example", publisher_tier=2,
                        published_at=now - timedelta(hours=hours_ago), first_seen_at=now, feed_id=f"{pub}.f",
                        quality_label=label, quality_score=70, story_id="s1",  # type: ignore[arg-type]
                        summary="A substantive publisher summary of the event for the reader.", substance="summary")

    members = [item("a", "reuters", 3), item("b", "cnbc", 2), item("c", "cnbc", 1, label="rejected")]
    store.upsert_news(members)
    store.upsert_stories([Story(
        id="s1", title="Story headline a", lead_item_id="a", item_ids=["a", "b", "c"], publishers=["reuters", "cnbc"],
        corroboration=2, first_seen_at=now, last_updated_at=now,
        sources=[{"item_id": m.id, "publisher_id": m.publisher_id, "published_at": m.published_at.isoformat()}
                 for m in members[:2]],  # the pipeline lists live members only (rejected ones never refresh a story)
    )])
    store.close()
    with TestClient(create_app(settings, start_runner=False)) as client:
        rows = client.get("/v1/markets/news", params={"hours": 24}).json()["data"]
        story_rows = client.get("/v1/markets/stories", params={"hours": 24}).json()["data"]
        single = client.get("/v1/markets/stories/s1").json()["data"]
        with_rejected = client.get("/v1/markets/stories/s1", params={"include_rejected": True}).json()["data"]
        detail = client.get("/v1/markets/news/a").json()["data"]
        missing = client.get("/v1/markets/stories/nope")
    (row,) = rows  # collapsed to one row per story
    assert row["story_size"] == 3 and row["story_corroboration"] == 2
    assert story_rows[0]["lead"]["story_corroboration"] == 2 and story_rows[0]["lead"]["story_size"] == 3
    assert single["lead"]["id"] == "a" and [i["id"] for i in single["items"]] == ["b", "a"]
    assert all(i["story_corroboration"] == 2 for i in single["items"])
    assert single["latest_published_at"] == members[1].published_at.isoformat()
    assert [i["id"] for i in with_rejected["items"]] == ["c", "b", "a"]
    assert detail["story_corroboration"] == 2 and detail["story_size"] == 3
    assert missing.status_code == 404
