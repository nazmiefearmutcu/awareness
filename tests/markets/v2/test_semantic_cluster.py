"""Embedding story matching: thresholds, entity rule, window and the anti-chaining centroid check."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np

from awareness.markets.models import EntityRef, NewsItem
from awareness.markets.news.semantic_cluster import STRONG, WITH_ENTITY, best_match, salient_entities

NOW = datetime(2026, 11, 29, 12, tzinfo=UTC)


def _item(iid: str, story: str | None = None, *, hours_ago: float = 1.0, entities: list[EntityRef] | None = None) -> NewsItem:
    return NewsItem(id=iid, url=f"https://x.example/{iid}", title=iid, publisher_id="p", publisher_name="P",
                    publisher_domain="x.example", publisher_tier=2, published_at=NOW - timedelta(hours=hours_ago),
                    first_seen_at=NOW, feed_id="f", story_id=story, entities=entities or [])


def _at(cos: float) -> np.ndarray:
    """Unit vector at the given cosine to (1, 0, 0)."""
    return np.array([cos, float(np.sqrt(1 - cos * cos)), 0.0], dtype=np.float32)


NVDA = EntityRef(type="equity", id="NVDA", name="Nvidia", confidence=0.95, mentions=2, salience=1.0)
TR = EntityRef(type="country", id="TR", name="TR", confidence=0.95, mentions=1, salience=1.0)
Q = np.array([1.0, 0.0, 0.0], dtype=np.float32)


def test_strong_similarity_joins_the_story() -> None:
    cand = _item("a", "s1")
    story, sim = best_match(_item("q"), Q, [cand], np.stack([_at(STRONG + 0.01)]))
    assert story == "s1" and sim > STRONG


def test_band_below_strong_needs_a_shared_market_entity() -> None:
    mid = _at((STRONG + WITH_ENTITY) / 2)
    assert best_match(_item("q"), Q, [_item("a", "s1")], np.stack([mid]))[0] is None
    shared = best_match(_item("q", entities=[NVDA]), Q, [_item("a", "s1", entities=[NVDA])], np.stack([mid]))
    assert shared[0] == "s1"


def test_a_shared_country_alone_is_not_enough() -> None:
    mid = _at((STRONG + WITH_ENTITY) / 2)
    assert salient_entities(_item("q", entities=[TR])) == set()
    assert best_match(_item("q", entities=[TR]), Q, [_item("a", "s1", entities=[TR])], np.stack([mid]))[0] is None


def test_outside_the_window_does_not_match() -> None:
    old = _item("a", "s1", hours_ago=60)
    assert best_match(_item("q"), Q, [old], np.stack([_at(0.99)]))[0] is None


def test_centroid_check_stops_chaining() -> None:
    # The story already drifted: one member is close to the query, the others point elsewhere.
    close = _item("a", "s1")
    far1, far2 = _item("b", "s1"), _item("c", "s1")
    vectors = np.stack([_at(0.95), np.array([0.0, 0.0, 1.0], dtype=np.float32), np.array([0.0, 0.2, 0.98], dtype=np.float32)])
    assert best_match(_item("q"), Q, [close, far1, far2], vectors)[0] is None
    # A coherent story of the same event is joined.
    tight = [_item("d", "s2"), _item("e", "s2")]
    assert best_match(_item("q"), Q, tight, np.stack([_at(0.96), _at(0.95)]))[0] == "s2"
