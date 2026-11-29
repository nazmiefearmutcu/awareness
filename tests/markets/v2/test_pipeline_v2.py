"""v2 news pipeline: Google News decoding, summaries/substance, origin caps, same-publisher dedup, story sources."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from awareness.markets.config import MarketsSettings
from awareness.markets.models import RawNewsItem
from awareness.markets.news.pipeline import NewsPipeline
from awareness.markets.sources.registry import PublisherRegistry
from awareness.markets.store import MarketsStore

NOW = datetime.now(UTC).replace(microsecond=0)
LONG_SUMMARY = (
    "Apple reported quarterly revenue of $124 billion, up 6% from a year earlier, as iPhone sales in China recovered "
    "and services revenue reached a record, the company said on Thursday."
)


class FakeDecoder:
    def __init__(self, mapping: dict[str, str]) -> None:
        self.mapping = mapping

    async def decode_many(self, urls, *, limit: int = 40):  # type: ignore[no-untyped-def]
        return {u: self.mapping[u] for u in urls if u in self.mapping}


@pytest.fixture()
def pipeline(tmp_path: Path) -> NewsPipeline:
    settings = MarketsSettings(data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon",
                               ml_enabled=False, fulltext=False)
    store = MarketsStore(settings.store_path)
    registry = PublisherRegistry.load(settings.config_file("publishers.yaml"))
    pipe = NewsPipeline.build(settings=settings, store=store, registry=registry, fetcher=None)
    pipe._now = lambda: NOW  # type: ignore[method-assign]
    return pipe


def _raw(url: str, title: str, *, summary: str | None = None, feed: str = "cnbc.world", publisher: str = "cnbc",
         author: str | None = "Jane Doe", hours_ago: float = 1.0, **extra: object) -> RawNewsItem:
    return RawNewsItem(url=url, title=title, summary=summary, published_at=NOW - timedelta(hours=hours_ago),
                       author=author, feed_id=feed, publisher_id=publisher, categories=["markets"], **extra)


async def test_gnews_redirect_is_decoded_before_ids(pipeline: NewsPipeline) -> None:
    redirect = "https://news.google.com/rss/articles/CBMiABC123?oc=5"
    target = "https://www.cnbc.com/2026/11/28/apple-earnings.html"
    pipeline.gnews_decoder = FakeDecoder({redirect: target})
    stored = await pipeline.process([_raw(redirect, "Apple revenue rises 6% as iPhone sales recover in China",
                                          summary=LONG_SUMMARY, feed="gnews.AAPL", publisher="google_news",
                                          origin_publisher_name="CNBC", origin_publisher_domain="cnbc.com")])
    (item,) = stored
    assert item.url == target and item.resolved_from == redirect
    assert item.substance == "summary" and item.summary_source == "feed"


async def test_meta_summary_fills_a_headline_and_lifts_substance(pipeline: NewsPipeline) -> None:
    async def meta(_f, url: str, title: str) -> str:  # type: ignore[no-untyped-def]
        return LONG_SUMMARY

    pipeline.meta_fetcher = meta
    pipeline.fetcher = object()  # type: ignore[assignment]
    pipeline._own_host = lambda d: True  # type: ignore[method-assign]
    (item,) = await pipeline.process([_raw("https://www.cnbc.com/a.html", "Apple revenue rises 6% as iPhone sales recover")])
    assert item.summary == LONG_SUMMARY and item.summary_source == "meta" and item.substance == "summary"


async def test_headline_only_item_is_low_and_explained(pipeline: NewsPipeline) -> None:
    (item,) = await pipeline.process([_raw("https://www.cnbc.com/b.html", "Apple revenue rises 6% as iPhone sales recover")])
    assert item.substance == "headline"
    assert item.quality_label in ("low", "rejected")
    assert any(r.startswith("substance:headline") for r in item.quality_reasons) or item.quality_label == "rejected"


async def test_syndicated_motley_fool_copy_is_capped_low(pipeline: NewsPipeline) -> None:
    raw = _raw("https://www.theglobeandmail.com/investing/markets/stocks/AAPL/pressreleases/1/3-stocks/",
               "Berkshire Hathaway's CEO Just Bought $9.6 Billion Worth of 1 of Buffett's Favorite Stocks",
               summary=LONG_SUMMARY + " The Motley Fool has positions in and recommends Apple.",
               feed="globe_and_mail.business", publisher="globe_and_mail", author="The Motley Fool")
    (item,) = await pipeline.process([raw])
    assert item.origin_publisher == "motley_fool"
    assert item.quality_label in ("low", "rejected")


async def test_same_publisher_repost_is_rejected_as_duplicate(pipeline: NewsPipeline) -> None:
    first = _raw("https://www.cnbc.com/c.html", "Fed holds rates steady and signals patience on cuts", summary=LONG_SUMMARY)
    await pipeline.process([first])
    again = _raw("https://www.cnbc.com/c-updated.html", "Fed holds rates steady and signals patience on cuts!",
                 summary=LONG_SUMMARY, hours_ago=0.5)
    (dup,) = await pipeline.process([again])
    assert dup.quality_label == "rejected" and dup.quality_reasons[0].startswith("duplicate_of:")


async def test_story_carries_sources_and_lead_with_substance(pipeline: NewsPipeline) -> None:
    a = _raw("https://www.cnbc.com/d.html", "Nvidia shares jump after record data center revenue beats estimates",
             summary=LONG_SUMMARY)
    b = _raw("https://www.bloomberg.com/news/articles/2026-11-28/nvidia-shares-jump-after-record-data-center-revenue",
             "Nvidia Shares Jump After Record Data Center Revenue Beats Estimates", feed="bloomberg.markets",
             publisher="bloomberg", author=None, hours_ago=0.8)
    stored = await pipeline.process([a, b])
    story_ids = {i.story_id for i in stored if i.story_id}
    assert len(story_ids) == 1
    story = pipeline.store.get_story(story_ids.pop())
    assert story is not None and len(story.sources) == 2
    lead = next(i for i in stored if i.id == story.lead_item_id)
    assert lead.substance in ("full", "summary")


async def test_stored_gnews_redirects_are_decoded_on_reenrich(pipeline: NewsPipeline) -> None:
    redirect = "https://news.google.com/rss/articles/CBMiXYZ789?oc=5"
    target = "https://www.cnbc.com/2026/11/28/fed-holds.html"
    pipeline.gnews_decoder = FakeDecoder({})
    (item,) = await pipeline.process([_raw(redirect, "Fed holds rates steady and signals patience on cuts",
                                           summary=LONG_SUMMARY, feed="gnews.SPY", publisher="google_news",
                                           origin_publisher_name="CNBC", origin_publisher_domain="cnbc.com")])
    assert item.url == redirect
    pipeline.gnews_decoder = FakeDecoder({redirect: target})
    assert await pipeline._decode_stored_gnews([item.id]) == 1
    stored = pipeline.store.get_news(item.id)
    assert stored is not None and stored.id == item.id
    assert stored.url == target and stored.resolved_from == redirect


async def test_recluster_joins_paraphrases_through_stored_embeddings(pipeline: NewsPipeline) -> None:
    a = _raw("https://www.cnbc.com/e.html", "Oil prices slide as OPEC+ weighs bigger output increase", summary=LONG_SUMMARY)
    b = _raw("https://www.reuters.com/markets/commodities/crude-falls-producers-mull-supply-boost",
             "Crude falls while producer group mulls supply boost", feed="reuters.markets", publisher="reuters",
             author=None, hours_ago=0.7)
    stored = await pipeline.process([a, b])
    assert len({i.story_id for i in stored}) == 2  # no lexical overlap, no embeddings yet

    class _Learned:
        embed_model = "test-model"

    pipeline.learned = _Learned()  # type: ignore[assignment]
    pipeline.store.put_embeddings("test-model", {stored[0].id: [1.0, 0.0, 0.0], stored[1].id: [0.99, 0.05, 0.0]})
    await pipeline.recluster()
    after = pipeline.store.get_news_many([i.id for i in stored])
    assert len({i.story_id for i in after}) == 1


async def test_recluster_rescores_items_whose_story_shrank(pipeline: NewsPipeline) -> None:
    raw = _raw("https://www.ft.com/content/abc", "Brent crude oil prices jump as Iran targets tankers in Hormuz",
               summary="Oil prices rose after attacks on tankers", feed="ft.world", publisher="ft",
               author=None)
    (item,) = await pipeline.process([raw])
    assert item.quality_label == "low"  # headline-only, nobody corroborates it
    inflated = item.model_copy(update={"quality_label": "standard", "quality_score": 70.0,
                                       "quality_reasons": ["tier2:+38", "corroboration:+10"]})
    pipeline.store.upsert_news([inflated])  # what a split mega-story left behind
    await pipeline.recluster()
    stored = pipeline.store.get_news(item.id)
    assert stored is not None and stored.quality_label == "low"
    assert not any(r.startswith("corroboration:") for r in stored.quality_reasons)
