"""FeedCollector time budget: exiting early must not leave an as_completed coroutine un-awaited."""

from __future__ import annotations

import gc
import warnings
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Literal, cast

import httpx
import pytest

from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import Fetcher
from awareness.markets.models import FeedSpec, NewsItem, Publisher, RawNewsItem
from awareness.markets.news import feeds
from awareness.markets.news.feeds import FeedCollector
from awareness.markets.sources.registry import PublisherRegistry
from awareness.markets.store import MarketsStore

NOW = datetime(2026, 11, 8, 12, 0, tzinfo=UTC)


class _FakePipeline:
    """Records each call and stores nothing; the collector counts the returned items as stored."""

    def __init__(self) -> None:
        self.calls: list[list[RawNewsItem]] = []

    async def process(self, raws: list[RawNewsItem]) -> list[NewsItem]:
        self.calls.append(list(raws))
        return cast(list[NewsItem], list(raws))


async def _no_sleep(_seconds: float) -> None:
    return None


def _feed(fid: str, url: str, kind: Literal["rss", "atom"] = "rss") -> FeedSpec:
    return FeedSpec(id=fid, url=url, categories=["markets"], poll_seconds=120, kind=kind)


def _publisher(pid: str, feed: FeedSpec) -> Publisher:
    return Publisher(id=pid, name=pid.upper(), domain=f"{pid}.com", tier=2, kind="financial_press", feeds=[feed])


async def test_budget_exit_leaves_no_coroutine_unawaited(
    markets_settings: MarketsSettings,
    store: MarketsStore,
    fixture_bytes: Callable[[str], bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = fixture_bytes("rss_cnbc_top.xml")
    feed_specs = [_feed(f"p{i}.top", f"https://feeds.test/p{i}") for i in range(3)]
    registry = PublisherRegistry([_publisher(f"p{i}", spec) for i, spec in enumerate(feed_specs)])
    pipeline = _FakePipeline()

    def serve(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"content-type": "application/xml"})

    # The clock stays at 0 until the first feed has been ingested, then jumps past the budget
    # (timeout_s * 0.6 = 540 s), so the budget is exceeded right after one feed is handled.
    monkeypatch.setattr(feeds.time, "monotonic", lambda: 1000.0 if pipeline.calls else 0.0)

    http = Fetcher(markets_settings, store, transport=httpx.MockTransport(serve), sleep=_no_sleep)
    ctx = CollectorContext(
        settings=markets_settings,
        store=store,
        http=http,
        registry=registry,
        pipeline=pipeline,
        now=lambda: NOW,
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = await FeedCollector().run(ctx)
        gc.collect()

    assert len(pipeline.calls) == 1, "exactly one feed should be ingested before the budget stops the run"
    assert "time_budget_reached: 2 feeds carried to next run" in result.notes
    never_awaited = [
        str(w.message) for w in caught if issubclass(w.category, RuntimeWarning) and "never awaited" in str(w.message)
    ]
    assert not never_awaited, f"as_completed coroutine left un-awaited: {never_awaited}"
