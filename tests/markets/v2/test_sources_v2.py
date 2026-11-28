"""T18 source registry checks: added, fixed and disabled publishers/feeds (no network)."""

from __future__ import annotations

from pathlib import Path

import pytest

from awareness.markets.config import PACKAGE_DATA_DIR
from awareness.markets.sources.registry import PublisherRegistry

PUBLISHERS_PATH = PACKAGE_DATA_DIR / "publishers.yaml"


@pytest.fixture(scope="module")
def registry() -> PublisherRegistry:
    return PublisherRegistry.load(Path(PUBLISHERS_PATH))


def _feed(registry: PublisherRegistry, feed_id: str):  # type: ignore[no-untyped-def]
    for publisher, feed in registry.feeds():
        if feed.id == feed_id:
            return publisher, feed
    raise AssertionError(f"feed not registered: {feed_id}")


def test_registry_loads(registry: PublisherRegistry) -> None:
    assert len(registry) >= 50
    assert len(registry.feeds()) >= 60


def test_every_feed_id_is_unique(registry: PublisherRegistry) -> None:
    ids = [feed.id for _, feed in registry.feeds()]
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize(
    ("publisher_id", "tier", "kind", "domain"),
    [
        ("us_census", 1, "official", "census.gov"),
        ("eia", 1, "official", "eia.gov"),
        ("foreks", 3, "financial_press", "foreks.com"),
    ],
)
def test_new_publishers_have_stated_tier_and_kind(
    registry: PublisherRegistry, publisher_id: str, tier: int, kind: str, domain: str
) -> None:
    publisher = registry.get(publisher_id)
    assert publisher is not None
    assert publisher.tier == tier
    assert publisher.kind == kind
    assert publisher.domain == domain


def test_foreks_is_turkish_and_not_paywalled(registry: PublisherRegistry) -> None:
    publisher = registry.get("foreks")
    assert publisher is not None
    assert publisher.region == "TR"
    assert publisher.languages == ["tr"]
    # Article pages returned full bodies to the bot UA on 2026-11-29 (no paywall marker).
    assert publisher.paywalled is False


@pytest.mark.parametrize(
    ("feed_id", "url_part", "categories"),
    [
        ("fed.monetary", "federalreserve.gov/feeds/press_monetary.xml", {"central_bank", "rates"}),
        ("fed.bcreg", "federalreserve.gov/feeds/press_bcreg.xml", {"regulation", "banks"}),
        ("census.indicators", "census.gov/economic-indicators/indicator.xml", {"economy"}),
        ("eia.today", "eia.gov/rss/todayinenergy.xml", {"energy", "commodities"}),
        ("cnbc.markets_alt", "cnbc.com/id/10001147/device/rss/rss.html", {"markets"}),
        ("ft.companies", "ft.com/companies?format=rss", {"business", "markets"}),
        ("bloomberg.politics", "feeds.bloomberg.com/politics/news.rss", {"geopolitics"}),
        ("foreks.news", "foreks.com/rss", {"markets", "economy"}),
    ],
)
def test_added_feeds_are_registered(
    registry: PublisherRegistry, feed_id: str, url_part: str, categories: set[str]
) -> None:
    _publisher, feed = _feed(registry, feed_id)
    assert url_part in feed.url
    assert feed.url.startswith("https://")
    assert set(feed.categories) == categories


def test_federal_reserve_feeds_belong_to_federal_reserve(registry: PublisherRegistry) -> None:
    publisher, _ = _feed(registry, "fed.bcreg")
    assert publisher.id == "federal_reserve"


def test_wsj_uses_dow_jones_feeds_only(registry: PublisherRegistry) -> None:
    wsj = registry.get("wsj")
    assert wsj is not None
    urls = [feed.url for feed in wsj.feeds]
    assert len(urls) == 4
    assert all(url.startswith("https://feeds.content.dowjones.io/public/rss/") for url in urls)
    for _publisher, feed in registry.feeds():
        assert "feeds.a.dj.com" not in feed.url, feed.id


def test_no_reddit_feeds(registry: PublisherRegistry) -> None:
    reddit = registry.get("reddit")
    assert reddit is not None
    assert reddit.feeds == []
    for _publisher, feed in registry.feeds():
        assert not feed.id.startswith("reddit."), feed.id
        assert "reddit.com" not in feed.url, feed.id


def test_disabled_feeds_are_removed_but_publishers_kept(registry: PublisherRegistry) -> None:
    for publisher_id in ("nasdaq", "ntv"):
        publisher = registry.get(publisher_id)
        assert publisher is not None, publisher_id
        assert publisher.feeds == [], publisher_id
    feed_ids = {feed.id for _, feed in registry.feeds()}
    assert "nasdaq.markets" not in feed_ids
    assert "ntv.ekonomi" not in feed_ids
    assert "marketwatch.realtime" not in feed_ids
    assert "marketwatch.marketpulse" not in feed_ids


def test_treasury_news_is_disabled_as_stale(registry: PublisherRegistry) -> None:
    # Newest item 2026-07-22 is 129 days old on 2026-11-29; the freshness rule (>=3 items, newest <=7 days) fails.
    treasury = registry.get("us_treasury")
    assert treasury is not None
    assert treasury.feeds == []
    feed_ids = {feed.id for _, feed in registry.feeds()}
    assert "treasury.news" not in feed_ids


def test_the_block_fulltext_stays_off_until_verified(registry: PublisherRegistry) -> None:
    # Article pages answered 403 with a Cloudflare challenge to the bot UA on 2026-11-29, so the
    # full-text claim could not be verified; the flag stays false (see the T18 report).
    the_block = registry.get("the_block")
    assert the_block is not None
    assert the_block.fetch_fulltext is False
