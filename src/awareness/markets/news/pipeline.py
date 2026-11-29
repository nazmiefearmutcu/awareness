"""News pipeline: RawNewsItem → enriched, quality-gated, clustered NewsItem in the store.

Stages (spec §5): publisher resolution → optional full-text extraction →
entities → taxonomy → sentiment (item + per entity) → quality gate → story
clustering (+ corroboration re-scoring of existing members) → importance →
persist items and stories.

All heavy CPU work (FinBERT, regex scanning) runs in a worker thread so the
collector event loop stays responsive. Components are injected so the
pipeline is testable with fakes; :meth:`NewsPipeline.build` wires the real ones.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from awareness.markets.config import MarketsSettings
from awareness.markets.http import Fetcher
from awareness.markets.models import (
    EntityRef,
    NewsItem,
    ProviderRef,
    Publisher,
    RawNewsItem,
    SentimentScore,
    Story,
)
from awareness.markets.news.feeds import repair_replacement_chars
from awareness.markets.sources.registry import PublisherRegistry, registered_domain
from awareness.markets.store import MarketsStore

log = logging.getLogger(__name__)

FILTER_ENTITY_TYPES = {"equity", "crypto", "fx", "commodity", "index"}
FLOOR_EVIDENCE_TYPES = {"equity", "crypto", "commodity", "index", "central_bank"}
SALIENT = 0.6  # title mention, or repeated body mentions
FINANCE_FEED_CATEGORIES = {
    "markets", "economy", "earnings", "business", "crypto", "central_bank", "rates",
    "equities", "commodities",
}
EXCERPT_CHARS = 400
# Bump when entity/taxonomy/sentiment/quality rules change: the service then re-enriches the
# recent window once at startup so stored items follow the current rules.
NLP_VERSION = "2026-11-29.v4"


# ── component protocols (implemented in nlp/, news/quality.py, news/cluster.py) ──


class _Linker(Protocol):
    def link(self, title: str, text: str | None = None, *, language: str | None = None) -> list[EntityRef]: ...


class _Taxonomy(Protocol):
    def classify(
        self,
        title: str,
        text: str | None,
        entities: list[EntityRef],
        *,
        publisher: Publisher | None = None,
        feed_categories: list[str] | None = None,
    ) -> Any: ...


class _Scorer(Protocol):
    @property
    def model(self) -> str: ...

    def score_many(self, texts: list[str]) -> list[SentimentScore]: ...

    def entity_sentiment(
        self, title: str, text: str | None, entities: list[EntityRef], *, max_sentences_per_entity: int = 4
    ) -> dict[str, SentimentScore]: ...


class _Gate(Protocol):
    def evaluate(
        self,
        item: NewsItem,
        publisher: Publisher | None,
        *,
        now: datetime,
        finance_relevance: float,
        corroboration: int = 1,
        timestamp_source: str = "feed",
        content_type_hint: str | None = None,
    ) -> Any: ...


class _Clusterer(Protocol):
    def find_story(self, item: NewsItem, candidates: list[NewsItem]) -> str | None: ...

    def new_story_id(self, item: NewsItem) -> str: ...

    def build_story(self, items: list[NewsItem], *, story_id: str) -> Story: ...

    @staticmethod
    def corroboration(items: list[NewsItem]) -> int: ...


Extractor = Callable[[Fetcher, str], Any]  # async (fetcher, url) -> ExtractedArticle | None


@dataclass
class _Draft:
    raw: RawNewsItem
    publisher: Publisher | None
    item: NewsItem
    timestamp_source: str
    content_type_hint: str | None = None
    text_for_nlp: str = ""
    # v2
    auto_generated: bool = False
    vector: Any = None
    corroborated: bool = False


@dataclass
class PipelineStats:
    received: int = 0
    skipped_existing: int = 0
    extracted: int = 0
    stored: int = 0
    rejected: int = 0
    stories_touched: int = 0
    rescored_members: int = 0
    notes: list[str] = field(default_factory=list)


def _excerpt(body: str | None, summary: str | None) -> str | None:
    source = (body or summary or "").strip()
    if not source:
        return None
    if len(source) <= EXCERPT_CHARS:
        return source
    cut = source[:EXCERPT_CHARS]
    space = cut.rfind(" ")
    return (cut[:space] if space > EXCERPT_CHARS * 0.6 else cut).rstrip(" ,.;:") + "…"


def _feed_floor_allowed(d: _Draft) -> bool:
    """False for a feed marked ``relevance_floor: false`` (a mixed economy section of a general outlet)."""
    pub = d.publisher
    if pub is None:
        return True
    feed = next((f for f in pub.feeds if f.id == d.raw.feed_id), None)
    return feed is None or feed.relevance_floor


class NewsPipeline:
    """Implements ``NewsPipelineProtocol`` (``await process(raws) -> stored items``)."""

    def __init__(
        self,
        *,
        settings: MarketsSettings,
        store: MarketsStore,
        registry: PublisherRegistry,
        fetcher: Fetcher | None,
        linker: _Linker,
        taxonomy: _Taxonomy,
        scorer: _Scorer,
        gate: _Gate,
        clusterer: _Clusterer,
        importance: Callable[..., float],
        extractor: Extractor | None = None,
        date_fetcher: Extractor | None = None,
        now: Callable[[], datetime] | None = None,
        learned: Any = None,
        origin_detector: Any = None,
        gnews_decoder: Any = None,
        meta_fetcher: Callable[..., Any] | None = None,
        linker_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.registry = registry
        self.fetcher = fetcher
        self.linker = linker
        # Rebuilds the linker from disk (see reload_reference); None means it cannot be reloaded.
        self._linker_factory = linker_factory
        self.taxonomy = taxonomy
        self.scorer = scorer
        self.gate = gate
        self.clusterer = clusterer
        self.importance = importance
        self.extractor = extractor
        self.date_fetcher = date_fetcher
        self._now = now or (lambda: datetime.now(UTC))
        self._lock = asyncio.Lock()
        self.last_stats = PipelineStats()
        # v2 components (all optional; each missing one falls back to the v1 behaviour)
        self.learned = learned
        self.origin_detector = origin_detector
        self.gnews_decoder = gnews_decoder
        self.meta_fetcher = meta_fetcher
        self._gate_v2 = _accepts(gate.evaluate, "corroborated_with_substance")

    # ── wiring ────────────────────────────────────────────────────────────

    @classmethod
    def build(
        cls,
        *,
        settings: MarketsSettings,
        store: MarketsStore,
        registry: PublisherRegistry,
        fetcher: Fetcher | None,
    ) -> NewsPipeline:
        """Wire the production components (imports are local so a missing module fails loudly here)."""
        from awareness.markets.news.cluster import StoryClusterer, publisher_names_from
        from awareness.markets.news.quality import QualityGate, compute_importance
        from awareness.markets.nlp.entities import EntityLinker
        from awareness.markets.nlp.sentiment import SentimentScorer
        from awareness.markets.nlp.taxonomy import TaxonomyClassifier

        def _linker() -> Any:
            return EntityLinker.from_settings(settings)

        extractor: Extractor | None = None
        date_fetcher: Extractor | None = None
        gnews_decoder: Any = None
        meta_fetcher: Callable[..., Any] | None = None
        if fetcher is not None:
            from awareness.markets.news.enrich import fetch_meta_summary
            from awareness.markets.news.extract import RobotsChecker, fetch_and_extract, fetch_published_date
            from awareness.markets.news.gnews_decode import GoogleNewsDecoder

            robots = RobotsChecker()
            gnews_decoder = GoogleNewsDecoder(user_agent=settings.bot_user_agent, kv=store)

            async def _meta(f: Fetcher, url: str, title: str) -> Any:
                return await fetch_meta_summary(f, url, title=title, robots=robots, user_agent=settings.bot_user_agent)

            meta_fetcher = _meta

            async def _dated(f: Fetcher, url: str) -> Any:
                return await fetch_published_date(f, url, robots=robots, user_agent=settings.bot_user_agent)

            date_fetcher = _dated
            if settings.fulltext:

                async def _extract(f: Fetcher, url: str) -> Any:
                    return await fetch_and_extract(f, url, robots=robots, user_agent=settings.bot_user_agent)

                extractor = _extract

        return cls(
            settings=settings,
            store=store,
            registry=registry,
            fetcher=fetcher,
            linker=_linker(),
            linker_factory=_linker,
            taxonomy=TaxonomyClassifier(settings.config_file("taxonomy.yaml")),
            scorer=SentimentScorer(settings.sentiment_backend, model_name=settings.finbert_model),
            gate=QualityGate(max_age_days=settings.max_item_age_days, rules_path=settings.config_file("quality_rules.yaml")),
            clusterer=StoryClusterer(
                window_hours=settings.cluster_window_hours,
                publisher_names=publisher_names_from(registry.all()),
            ),
            importance=compute_importance,
            extractor=extractor,
            date_fetcher=date_fetcher,
            learned=_learned_models(settings),
            origin_detector=_origin_detector(),
            gnews_decoder=gnews_decoder,
            meta_fetcher=meta_fetcher,
        )

    def reload_reference(self) -> bool:
        """Rebuild the entity linker so a freshly downloaded SEC ticker list takes effect.

        The linker is read from disk once at build time; without this a running service would
        never link to tickers that were downloaded after it started. Synchronous (run it in a
        thread). The swap is a single attribute assignment, so ``_enrich`` in a worker thread sees
        either the old or the new linker. A factory error propagates and the old linker stays.
        """
        if self._linker_factory is None:
            return False
        new_linker = self._linker_factory()
        self.linker = new_linker
        return True

    # ── public API ────────────────────────────────────────────────────────

    async def process(self, raws: list[RawNewsItem]) -> list[NewsItem]:
        async with self._lock:  # one batch at a time keeps clustering consistent
            return await self._process(raws)

    async def _process(self, raws: list[RawNewsItem]) -> list[NewsItem]:
        stats = PipelineStats(received=len(raws))
        now = self._now()
        raws, resolved_from = await self._resolve_gnews(raws)
        unique: dict[str, RawNewsItem] = {}
        for raw in raws:
            unique.setdefault(NewsItem.id_for_url(raw.url), raw)
        existing = self.store.news_exists(unique.keys())
        stats.skipped_existing = len(existing)
        todo = [(item_id, raw) for item_id, raw in unique.items() if item_id not in existing]
        if not todo:
            self.last_stats = stats
            return []

        drafts = [self._draft(item_id, raw, now) for item_id, raw in todo]
        for d in drafts:
            if d.raw.url in resolved_from:
                d.item = d.item.model_copy(update={"resolved_from": resolved_from[d.raw.url]})
        stats.extracted = await self._extract_fulltext(drafts)
        await self._date_undated(drafts)
        await self._enrich_summaries(drafts)
        await asyncio.to_thread(self._enrich, drafts, now)

        stored, touched_stories, rescored = await asyncio.to_thread(self._cluster_and_persist, drafts, now)
        stats.stored = len(stored)
        stats.rejected = sum(1 for d in drafts if d.item.quality_label == "rejected")
        stats.stories_touched = len(touched_stories)
        stats.rescored_members = len(rescored)
        self.last_stats = stats
        log.info(
            "news pipeline: received=%d new=%d stored=%d rejected=%d stories=%d rescored=%d",
            stats.received, len(todo), stats.stored, stats.rejected, stats.stories_touched, stats.rescored_members,
        )
        return stored

    def _cluster_and_persist(
        self, drafts: list[_Draft], now: datetime
    ) -> tuple[list[NewsItem], list[Story], list[NewsItem]]:
        stored, touched_stories, rescored = self._cluster_and_score(drafts, now)
        self.store.upsert_news([*stored, *rescored])
        if touched_stories:
            self.store.upsert_stories(touched_stories)
        self._persist_vectors(drafts)
        return stored, touched_stories, rescored

    async def recluster(self, *, hours: int | None = None) -> int:
        """Re-run story clustering over the recent window (after a rule change or at startup).

        Items are replayed in publication order against the stories formed so far; story rows are
        rebuilt and members re-scored for their corroboration. Returns the number of items whose
        story or score changed.
        """
        async with self._lock:
            return await asyncio.to_thread(self._recluster_sync, min(hours or 24, 24))

    async def reenrich(self, *, hours: int = 96, chunk: int = 64) -> int:
        """Re-run entities, taxonomy, sentiment, quality and importance over stored recent items.

        Newest first, in chunks: each chunk is persisted on its own and the pipeline lock is released between
        chunks, so fresh feed items are not held back behind a long re-enrichment on a busy host.
        """
        now = self._now()
        ids = [i.id for i in self.store.recent_news(now - timedelta(hours=hours), min_quality="rejected", limit=20000)]
        done = 0
        for start in range(0, len(ids), chunk):
            await self._decode_stored_gnews(ids[start : start + chunk])
            async with self._lock:
                done += await asyncio.to_thread(self._reenrich_sync, hours, ids[start : start + chunk])
        log.info("reenrich: %d items re-scored with NLP %s", done, NLP_VERSION)
        return done

    def _reenrich_sync(self, hours: int, only_ids: list[str] | None = None) -> int:
        now = self._now()
        if only_ids is not None:
            items = self.store.get_news_many(only_ids)
        else:
            items = self.store.recent_news(now - timedelta(hours=hours), min_quality="rejected", limit=20000)
        drafts: list[_Draft] = []
        for stored in items:
            # Stored rows predating the U+FFFD repair are cleaned on the NLP_VERSION re-run.
            item = stored.model_copy(
                update={
                    "title": repair_replacement_chars(stored.title) or stored.title,
                    "summary": repair_replacement_chars(stored.summary),
                }
            )
            raw = RawNewsItem(
                url=item.url, title=item.title, summary=item.summary, published_at=item.published_at,
                author=item.author, feed_id=item.feed_id, publisher_id=item.publisher_id,
                categories=list(item.categories), language=item.language, body_text=item.body_text,
                fetched_at=item.first_seen_at,
            )
            publisher = self.registry.get(item.publisher_id)
            ts_source = "fetched" if "missing_timestamp" in item.quality_reasons else "feed"
            draft = _Draft(raw=raw, publisher=publisher, item=item, timestamp_source=ts_source)
            drafts.append(draft)
        for start in range(0, len(drafts), 64):
            batch = drafts[start : start + 64]
            for d in batch:  # stored rows predating v2 get their substance / summary provenance once
                self._apply_summaries_sync(d)
            self._enrich(batch, now)
        updated = [d.item.model_copy(update={"first_seen_at": orig.first_seen_at}) for d, orig in zip(drafts, items, strict=True)]
        if updated:
            self.store.upsert_news(updated)
        self._persist_vectors(drafts)
        return len(updated)

    def _recluster_sync(self, hours: int) -> int:
        now = self._now()
        items = [
            i for i in self.store.recent_news(now - timedelta(hours=hours), min_quality="low", limit=3000)
            if i.quality_label != "rejected"
        ]
        items.sort(key=lambda i: (i.published_at, i.id))
        vectors = self._pool_vectors(items)
        processed: list[NewsItem] = []
        assigned: dict[str, str] = {}
        for item in items:
            probe = item.model_copy(update={"story_id": None})
            story_id = self.clusterer.find_story(probe, processed)
            if story_id is None and item.id in vectors:
                draft = _Draft(raw=RawNewsItem(url=item.url, title=item.title, feed_id=item.feed_id,
                                               publisher_id=item.publisher_id),
                               publisher=None, item=probe, timestamp_source="feed", vector=vectors[item.id])
                story_id = self._semantic_story(draft, processed, vectors)
            story_id = story_id or self.clusterer.new_story_id(item)
            assigned[item.id] = story_id
            processed.append(item.model_copy(update={"story_id": story_id}))
        groups: dict[str, list[NewsItem]] = {}
        for item in processed:
            groups.setdefault(item.story_id or item.id, []).append(item)
        changed: list[NewsItem] = []
        stories: list[Story] = []
        original = {i.id: i for i in items}
        for story_id, group in groups.items():
            corroboration = self.clusterer.corroboration(group)
            refreshed: list[NewsItem] = []
            for item in group:
                base = original[item.id]
                updated = item
                # Always re-score: a stored score may still carry the corroboration of a story this item no longer
                # belongs to (its story id can survive a split when it was the story's first item).
                rescored = self._rescore_existing(
                    item, now, corroboration, corroborated=_corroborated_with_substance(item, group)
                )
                if rescored is not None:
                    updated = rescored.model_copy(update={"story_id": story_id})
                if updated.story_id != base.story_id or updated.quality_score != base.quality_score:
                    changed.append(updated)
                refreshed.append(updated)
            stories.append(_story_v2(self.clusterer.build_story(refreshed, story_id=story_id), refreshed))
        if changed:
            self.store.upsert_news(changed)
        self.store.upsert_stories(stories)
        orphans = self.store.delete_orphan_stories()
        log.info(
            "recluster: %d items, %d stories, %d changed, %d orphan stories removed",
            len(items), len(stories), len(changed), orphans,
        )
        return len(changed)

    # ── v2 stages ─────────────────────────────────────────────────────────

    async def _resolve_gnews(self, raws: list[RawNewsItem]) -> tuple[list[RawNewsItem], dict[str, str]]:
        """Decode Google News redirect URLs to the publisher URL before ids are computed (so the same article
        from a direct feed and from Google News is one item). Returns (raws, {new url: redirect url})."""
        if self.gnews_decoder is None:
            return raws, {}
        from awareness.markets.news.feeds import canonicalize_url
        from awareness.markets.news.gnews_decode import is_gnews_redirect

        redirects = [r.url for r in raws if is_gnews_redirect(r.url)]
        if not redirects:
            return raws, {}
        try:
            decoded = await self.gnews_decoder.decode_many(redirects, limit=40)
        except Exception as exc:  # decoding is best-effort; the gate caps unresolved links
            log.warning("google news decoding failed: %s", exc)
            return raws, {}
        out: list[RawNewsItem] = []
        resolved_from: dict[str, str] = {}
        for raw in raws:
            target = decoded.get(raw.url)
            if not target:
                out.append(raw)
                continue
            url = canonicalize_url(target)
            resolved_from[url] = raw.url
            out.append(raw.model_copy(update={"url": url}))
        return out, resolved_from

    async def _decode_stored_gnews(self, ids: list[str]) -> int:
        """Stored items still pointing at a Google News redirect get the publisher URL (their id is kept)."""
        if self.gnews_decoder is None:
            return 0
        from awareness.markets.news.feeds import canonicalize_url
        from awareness.markets.news.gnews_decode import is_gnews_redirect

        items = [i for i in self.store.get_news_many(ids) if is_gnews_redirect(i.url)]
        if not items:
            return 0
        try:
            decoded = await self.gnews_decoder.decode_many([i.url for i in items], limit=40)
        except Exception as exc:  # best effort
            log.warning("google news decoding of stored items failed: %s", exc)
            return 0
        if not decoded:
            return 0
        async with self._lock:  # re-read under the lock so a concurrent rescoring is not overwritten
            fresh = self.store.get_news_many([i.id for i in items])
            updated = [
                i.model_copy(update={"url": canonicalize_url(decoded[i.url]), "resolved_from": i.url})
                for i in fresh if decoded.get(i.url)
            ]
            if updated:
                self.store.upsert_news(updated)
        return len(updated)

    def _apply_summaries_sync(self, d: _Draft) -> None:
        """Feed summary cleaned, or a lead summary from the body; then the item's substance (no network)."""
        from awareness.markets.news.enrich import clean_summary, lead_summary, substance_of

        title = d.item.title
        body = d.item.body_text or ""
        cleaned = clean_summary(d.item.summary, title)
        source = d.item.summary_source if cleaned and d.item.summary_source in ("meta", "lead") else ("feed" if cleaned else None)
        summary = cleaned
        if cleaned is None and body:
            summary = lead_summary(body, title)
            source = "lead" if summary else None
        # A boilerplate feed summary (title echo, "Read more") is kept as published but gives no substance.
        stored_summary = summary if summary is not None else d.item.summary
        d.item = d.item.model_copy(update={
            "summary": stored_summary,
            "summary_source": source,
            "excerpt": _excerpt(d.item.body_text, summary),
            "substance": substance_of(title, summary, d.item.body_text),
        })

    async def _enrich_summaries(self, drafts: list[_Draft]) -> None:
        for d in drafts:
            self._apply_summaries_sync(d)
        if self.meta_fetcher is None or self.fetcher is None:
            return
        targets = [
            d for d in drafts
            if d.item.summary_source is None and not d.item.body_text and d.publisher is not None and self._own_host(d)
        ][:30]
        if not targets:
            return
        sem = asyncio.Semaphore(max(1, self.settings.fulltext_concurrency))
        fetcher, meta_fetcher = self.fetcher, self.meta_fetcher

        async def one(d: _Draft) -> None:
            async with sem:
                try:
                    meta = await meta_fetcher(fetcher, d.item.url, d.item.title)
                except Exception as exc:  # best effort
                    log.debug("meta summary failed for %s: %s", d.item.url, exc)
                    return
            if meta:
                from awareness.markets.news.enrich import substance_of

                d.item = d.item.model_copy(update={
                    "summary": meta,
                    "summary_source": "meta",
                    "excerpt": _excerpt(None, meta),
                    "substance": substance_of(d.item.title, meta, d.item.body_text),
                })

        await asyncio.gather(*(one(d) for d in targets))

    def _apply_origin(self, drafts: list[_Draft]) -> None:
        if self.origin_detector is None:
            return
        for d in drafts:
            try:
                verdict = self.origin_detector.detect(
                    title=d.item.title, url=d.item.url, author=d.item.author, summary=d.item.summary,
                    body_text=d.item.body_text, publisher_id=d.item.publisher_id,
                )
            except Exception as exc:  # a rule error must not drop the item
                log.warning("origin detection failed for %s: %s", d.item.url, exc)
                continue
            d.auto_generated = bool(verdict.auto_generated)
            d.item = d.item.model_copy(update={"origin_publisher": verdict.origin})

    def _apply_learned(self, drafts: list[_Draft]) -> list[SentimentScore] | None:
        """Embeddings + learned relevance on every draft; returns learned sentiment scores (or None)."""
        if self.learned is None or not drafts or not self.learned.available:
            return None
        from awareness.markets.news.relevance import item_text

        try:
            vectors = self.learned.embed([item_text(d.item) for d in drafts])
            relevance = self.learned.relevance(vectors)
            sentiment = self.learned.sentiment(vectors)
        except Exception as exc:  # reported, never silent: the v1 rules still gate the batch
            log.error("learned models failed on a batch of %d: %s", len(drafts), exc)
            return None
        for d, vec, rel in zip(drafts, vectors, relevance, strict=True):
            d.vector = vec
            d.item = d.item.model_copy(update={"relevance": rel})
        return sentiment

    def _persist_vectors(self, drafts: list[_Draft]) -> None:
        if self.learned is None:
            return
        vectors = {d.item.id: d.vector for d in drafts if d.vector is not None and d.item.quality_label != "rejected"}
        if vectors:
            try:
                self.store.put_embeddings(self.learned.embed_model, vectors)
            except Exception as exc:
                log.warning("embedding persistence failed: %s", exc)

    def _pool_vectors(self, pool: list[NewsItem]) -> dict[str, Any]:
        if self.learned is None or not pool:
            return {}
        try:
            return dict(self.store.get_embeddings(self.learned.embed_model, [n.id for n in pool]))
        except Exception as exc:
            log.warning("embedding lookup failed: %s", exc)
            return {}

    def _semantic_story(self, d: _Draft, pool: list[NewsItem], vectors: dict[str, Any]) -> str | None:
        if d.vector is None or not vectors:
            return None
        import numpy as np

        from awareness.markets.news.semantic_cluster import best_match

        candidates = [n for n in pool if n.id in vectors and n.story_id and n.id != d.item.id]
        if not candidates:
            return None
        matrix = np.asarray([vectors[n.id] for n in candidates], dtype=np.float32)
        story_id, _sim = best_match(d.item, np.asarray(d.vector, dtype=np.float32), candidates, matrix)
        return story_id

    # ── stages ────────────────────────────────────────────────────────────

    def _resolve_publisher(self, raw: RawNewsItem) -> Publisher | None:
        if raw.origin_publisher_domain:
            pub = self.registry.by_domain(raw.origin_publisher_domain)
            if pub is not None:
                return pub
        if raw.origin_publisher_name:
            pub = self.registry.by_name(raw.origin_publisher_name)
            if pub is not None:
                return pub
        pub = self.registry.get(raw.publisher_id)
        if pub is not None and pub.kind == "aggregator" and raw.origin_publisher_domain:
            return None  # aggregator item from an unregistered origin → unknown publisher
        return pub

    def _draft(self, item_id: str, raw: RawNewsItem, now: datetime) -> _Draft:
        publisher = self._resolve_publisher(raw)
        fetched_at = raw.fetched_at or now
        if raw.published_at is not None:
            published_at, ts_source = raw.published_at, "feed"
        else:
            published_at, ts_source = fetched_at, "fetched"
        domain = (
            publisher.domain
            if publisher
            else (registered_domain(raw.origin_publisher_domain) or registered_domain(raw.url) or "unknown")
        )
        item = NewsItem(
            id=item_id,
            url=raw.url,
            title=raw.title.strip(),
            summary=raw.summary,
            body_text=raw.body_text,
            excerpt=_excerpt(raw.body_text, raw.summary),
            publisher_id=publisher.id if publisher else (raw.origin_publisher_name or raw.publisher_id),
            publisher_name=publisher.name if publisher else (raw.origin_publisher_name or raw.publisher_id),
            publisher_domain=domain,
            publisher_tier=publisher.tier if publisher else 5,
            author=raw.author,
            language=(raw.language or (publisher.languages[0] if publisher and publisher.languages else "en"))[:8],
            region=publisher.region if publisher else None,
            published_at=published_at,
            first_seen_at=now,
            feed_id=raw.feed_id,
            categories=list(raw.categories),
            is_paywalled=bool(publisher.paywalled) if publisher else False,
            word_count=len((raw.body_text or "").split()),
            sources=[ProviderRef(provider=raw.feed_id, url=raw.url, fetched_at=fetched_at)],
        )
        return _Draft(raw=raw, publisher=publisher, item=item, timestamp_source=ts_source)

    async def _extract_fulltext(self, drafts: list[_Draft]) -> int:
        if self.extractor is None or self.fetcher is None or not self.settings.fulltext:
            return 0
        eligible = [
            d
            for d in drafts
            if d.publisher is not None
            and d.publisher.fetch_fulltext
            and not d.publisher.paywalled
            and d.publisher.tier <= 3
            and not d.item.body_text
            and self._own_host(d)
        ]
        if not eligible:
            return 0
        sem = asyncio.Semaphore(max(1, self.settings.fulltext_concurrency))
        fetcher = self.fetcher
        extractor = self.extractor

        async def one(d: _Draft) -> bool:
            async with sem:
                try:
                    art = await extractor(fetcher, d.item.url)
                except Exception as exc:  # extraction is best-effort
                    log.debug("extract failed for %s: %s", d.item.url, exc)
                    return False
            if art is None or not getattr(art, "text", None):
                return False
            text = str(art.text)
            update: dict[str, Any] = {
                "body_text": text,
                "word_count": int(getattr(art, "word_count", 0) or len(text.split())),
                "excerpt": _excerpt(text, d.item.summary),
            }
            if not d.item.author and getattr(art, "author", None):
                update["author"] = art.author
            art_published = getattr(art, "published_at", None)
            if d.timestamp_source == "fetched" and art_published is not None:
                update["published_at"] = art_published
                d.timestamp_source = "article"
            d.item = d.item.model_copy(update=update)
            return True

        results = await asyncio.gather(*(one(d) for d in eligible))
        return sum(1 for r in results if r)

    async def _date_undated(self, drafts: list[_Draft]) -> int:
        """Undated feed items from registered tier 1-3 publishers: read the publication time from
        the publisher's own page (meta tags). Items that stay undated are rejected by the gate."""
        if self.date_fetcher is None or self.fetcher is None:
            return 0
        targets = [
            d for d in drafts
            if d.timestamp_source == "fetched" and d.publisher is not None and d.publisher.tier <= 3
            and self._own_host(d)
        ][:40]
        if not targets:
            return 0
        sem = asyncio.Semaphore(max(1, self.settings.fulltext_concurrency))
        fetcher, date_fetcher = self.fetcher, self.date_fetcher

        async def one(d: _Draft) -> bool:
            async with sem:
                try:
                    published = await date_fetcher(fetcher, d.item.url)
                except Exception as exc:  # best effort
                    log.debug("date fetch failed for %s: %s", d.item.url, exc)
                    return False
            if published is None:
                return False
            d.item = d.item.model_copy(update={"published_at": published})
            d.timestamp_source = "article"
            return True

        return sum(1 for ok in await asyncio.gather(*(one(d) for d in targets)) if ok)

    def _own_host(self, d: _Draft) -> bool:
        """Fetch article pages only on the publisher's own (public) host — never a feed-supplied
        third-party or internal address."""
        url = d.item.url
        if not url.startswith(("http://", "https://")) or d.publisher is None:
            return False
        host_pub = self.registry.by_domain(url)
        if host_pub is None or host_pub.id != d.publisher.id:
            return False
        try:
            from awareness.sources.feeds import is_public_fetch_url

            return bool(is_public_fetch_url(url))
        except Exception:  # helper unavailable: host check above already limits the target
            return True

    def _score_many(self, texts: list[str], languages: list[str]) -> list[SentimentScore]:
        """Language-aware scoring when the scorer supports it (FinBERT is English-only)."""
        try:
            return self.scorer.score_many(texts, languages=languages)  # type: ignore[call-arg]
        except TypeError:
            return self.scorer.score_many(texts)

    def _entity_sentiment(self, d: _Draft, relevant: list[EntityRef]) -> dict[str, SentimentScore]:
        try:
            return self.scorer.entity_sentiment(  # type: ignore[call-arg]
                d.item.title, d.text_for_nlp or None, relevant, language=d.item.language
            )
        except TypeError:
            return self.scorer.entity_sentiment(d.item.title, d.text_for_nlp or None, relevant)

    @staticmethod
    def _relevance_floor(d: _Draft, relevance: float, negative_hit: bool = False, *, evidence: bool = True) -> float:
        """Wires, financial press and specialists on finance-section feeds are business coverage by
        construction: keyword recall gaps (a company the linker does not know yet) must not hide them.
        The floor (0.5) allows ``standard`` but never ``premium`` (which needs real evidence), and it
        is NOT applied when a non-finance class (sports, celebrity, lifestyle…) matched, nor when the
        item shows no market evidence at all (no topic, no asset class, no finance entity): a soft
        feature on an economy feed (a university lab, a greenhouse project) is not market news."""
        pub = d.publisher
        finance_feed = bool(set(d.raw.categories) & FINANCE_FEED_CATEGORIES)
        if negative_hit or pub is None or not evidence:
            return relevance
        if not _feed_floor_allowed(d):
            return relevance
        if pub.kind in {"wire", "financial_press", "specialist"} and finance_feed:
            return max(relevance, 0.5)
        return relevance

    def _enrich(self, drafts: list[_Draft], now: datetime) -> None:
        self._apply_origin(drafts)
        learned_sent = self._apply_learned(drafts)
        texts: list[str] = []
        for d in drafts:
            body = d.item.body_text or ""
            d.text_for_nlp = " ".join(x for x in (d.item.summary or "", body[:3000]) if x).strip()
            entities = self.linker.link(d.item.title, d.text_for_nlp or None, language=d.item.language)
            tax = self.taxonomy.classify(
                d.item.title,
                d.text_for_nlp or None,
                entities,
                publisher=d.publisher,
                # A feed that opted out of the finance-feed floor gives no category prior either.
                feed_categories=list(d.raw.categories) if _feed_floor_allowed(d) else [],
            )
            d.content_type_hint = getattr(tax, "content_type_hint", None)
            # Filters/aggregates use only SALIENT entities (title mention or repeated body mention);
            # tangential mentions stay in `entities` for display only.
            symbols = [e.id for e in entities if e.type in FILTER_ENTITY_TYPES and e.salience >= SALIENT]
            countries = [e.id for e in entities if e.type == "country" and e.salience >= 0.5]
            topics = list(getattr(tax, "topics", []) or [])
            asset_classes = list(getattr(tax, "asset_classes", []) or [])
            # Content evidence for the finance-feed floor: a topic, or a finance entity the story is
            # about (salient and confident). Asset classes are not evidence (feed hints and loose
            # patterns set them), and neither are currencies (an amount in TL or dollars).
            market_evidence = bool(topics) or any(
                (e.type in FLOOR_EVIDENCE_TYPES) and e.salience >= SALIENT and e.confidence >= 0.8
                for e in entities
            )
            d.item = d.item.model_copy(
                update={
                    "entities": entities,
                    "symbols": list(dict.fromkeys(symbols)),
                    "countries": list(dict.fromkeys(countries)),
                    "asset_classes": asset_classes,
                    "topics": topics,
                    "finance_relevance": max(
                        self._relevance_floor(
                            d,
                            float(getattr(tax, "finance_relevance", 0.0) or 0.0),
                            bool(getattr(tax, "negative_hit", False)),
                            evidence=market_evidence,
                        ),
                        float((d.item.relevance or {}).get("market") or 0.0),  # learned relevance, when available
                    ),
                }
            )
            lead = d.item.title if not d.item.summary else f"{d.item.title}. {d.item.summary[:400]}"
            texts.append(lead)
        languages = [d.item.language for d in drafts]
        scores = self._score_many(texts, languages) if texts else []
        if learned_sent is not None:
            from awareness.markets.nlp.sentiment import is_english

            # FinBERT is English-only: non-English items use the multilingual learned head instead of the lexicon.
            scores = [
                sc if is_english(lang) else ls for sc, ls, lang in zip(scores, learned_sent, languages, strict=True)
            ]
        for d, score in zip(drafts, scores, strict=True):
            ent_sent: dict[str, SentimentScore] = {}
            relevant = [
                e for e in d.item.entities
                if (e.type in FILTER_ENTITY_TYPES or e.type == "central_bank") and e.salience >= SALIENT
            ]
            if relevant:
                ent_sent = self._entity_sentiment(d, relevant)
            d.item = d.item.model_copy(update={"sentiment": score, "entity_sentiment": ent_sent})
            self._apply_quality(d, now, corroboration=1)

    def _apply_quality(self, d: _Draft, now: datetime, *, corroboration: int) -> None:
        extra: dict[str, Any] = (
            {"corroborated_with_substance": d.corroborated, "auto_generated": d.auto_generated} if self._gate_v2 else {}
        )
        verdict = self.gate.evaluate(
            d.item,
            d.publisher,
            now=now,
            finance_relevance=d.item.finance_relevance,
            corroboration=corroboration,
            timestamp_source=d.timestamp_source,
            content_type_hint=d.content_type_hint,
            **extra,
        )
        d.item = d.item.model_copy(
            update={
                "quality_score": float(verdict.score),
                "quality_label": verdict.label,
                "quality_reasons": list(verdict.reasons),
                "content_type": verdict.content_type,
            }
        )
        d.item = d.item.model_copy(update={"importance": float(self.importance(d.item, corroboration=corroboration))})

    def _cluster_and_score(  # noqa: PLR0912 - one linear pass: dedup, match, regroup, rescore
        self, drafts: list[_Draft], now: datetime
    ) -> tuple[list[NewsItem], list[Story], list[NewsItem]]:
        window = timedelta(hours=self.settings.cluster_window_hours)
        pool: list[NewsItem] = self.store.cluster_candidates(now - window, limit=3000)
        members: dict[str, dict[str, NewsItem]] = {}
        for n in pool:
            members.setdefault(n.story_id or n.id, {})[n.id] = n
        new_story_ids: set[str] = set()
        vectors = self._pool_vectors(pool)
        for d in drafts:
            if d.item.quality_label == "rejected":
                continue
            duplicate = _same_publisher_duplicate(d.item, pool)
            if duplicate is not None:
                d.item = d.item.model_copy(update={
                    "quality_label": "rejected", "quality_score": 0.0, "importance": 0.0,
                    "quality_reasons": [f"duplicate_of:{duplicate.id}"],
                })
                continue
            story_id = self.clusterer.find_story(d.item, pool) or self._semantic_story(d, pool, vectors)
            story_id = story_id or self.clusterer.new_story_id(d.item)
            if d.vector is not None:
                vectors[d.item.id] = d.vector
            d.item = d.item.model_copy(update={"story_id": story_id})
            pool.append(d.item)
            members.setdefault(story_id, {})[d.item.id] = d.item
            new_story_ids.add(story_id)

        stored: list[NewsItem] = []
        rescored: list[NewsItem] = []
        stories: list[Story] = []
        draft_by_id = {d.item.id: d for d in drafts}
        for story_id in new_story_ids:
            group = list(members[story_id].values())
            corroboration = self.clusterer.corroboration(group)
            refreshed: list[NewsItem] = []
            for item in group:
                draft = draft_by_id.get(item.id)
                corroborated = _corroborated_with_substance(item, group)
                if draft is not None:
                    draft.corroborated = corroborated
                    if corroboration > 1:
                        self._apply_quality(draft, now, corroboration=corroboration)
                    refreshed.append(draft.item)
                elif corroboration > 1:
                    updated = self._rescore_existing(item, now, corroboration, corroborated=corroborated)
                    if updated is not None:
                        rescored.append(updated)
                        refreshed.append(updated)
                    else:
                        refreshed.append(item)
                else:
                    refreshed.append(item)
            stories.append(_story_v2(self.clusterer.build_story(refreshed, story_id=story_id), refreshed))
        for d in drafts:
            stored.append(d.item)
        return stored, stories, rescored

    def _rescore_existing(
        self, item: NewsItem, now: datetime, corroboration: int, *, corroborated: bool = False
    ) -> NewsItem | None:
        publisher = self.registry.get(item.publisher_id)
        if publisher is None:
            return None
        extra: dict[str, Any] = {"corroborated_with_substance": corroborated} if self._gate_v2 else {}
        verdict = self.gate.evaluate(
            item,
            publisher,
            now=now,
            finance_relevance=item.finance_relevance,
            corroboration=corroboration,
            timestamp_source="feed",
            content_type_hint=item.content_type,
            **extra,
        )
        if verdict.label == "rejected":
            return None  # stale by now: keep the stored verdict
        updated = item.model_copy(
            update={
                "quality_score": float(verdict.score),
                "quality_label": verdict.label,
                "quality_reasons": list(verdict.reasons),
            }
        )
        updated = updated.model_copy(update={"importance": float(self.importance(updated, corroboration=corroboration))})
        if (
            updated.quality_score == item.quality_score
            and updated.importance == item.importance
            and updated.quality_label == item.quality_label
        ):
            return None
        return updated


def _accepts(func: Callable[..., Any], name: str) -> bool:
    """Whether ``func`` takes keyword ``name`` (test fakes and older gates may not)."""
    import inspect

    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _learned_models(settings: MarketsSettings) -> Any:
    if not settings.ml_enabled or not settings.embed_model:
        return None
    from awareness.markets.news.relevance import get_models

    return get_models(settings.embed_model)


def _origin_detector() -> Any:
    try:
        from awareness.markets.news.origin import default_detector

        return default_detector()
    except Exception as exc:  # rules file broken: report, keep the pipeline running on the other rules
        log.error("origin detector unavailable: %s", exc)
        return None


_TITLE_NORM = re.compile(r"[\W_]+", re.UNICODE)
DUPLICATE_WINDOW = timedelta(hours=48)
_SUBSTANCE_RANK = {"full": 0, "summary": 1, "headline": 2, None: 3}


def _norm_title(title: str) -> str:
    return _TITLE_NORM.sub(" ", (title or "").lower()).strip()


def _same_publisher_duplicate(item: NewsItem, pool: Sequence[NewsItem]) -> NewsItem | None:
    """A stored item from the same publisher with the same normalised title within 48 h (a re-post)."""
    key = _norm_title(item.title)
    for other in pool:
        if (
            other.id != item.id
            and other.publisher_id == item.publisher_id
            and abs(other.published_at - item.published_at) <= DUPLICATE_WINDOW
            and _norm_title(other.title) == key
        ):
            return other
    return None


def _corroborated_with_substance(item: NewsItem, group: Sequence[NewsItem]) -> bool:
    """Another publisher in the item's story has real substance (its summary can stand in for a headline)."""
    return any(
        o.id != item.id and o.publisher_id != item.publisher_id and o.substance in ("full", "summary")
        and o.quality_label != "rejected"
        for o in group
    )


def _story_v2(story: Story, members: Sequence[NewsItem]) -> Story:
    """Lead = the member with the most substance (then tier, importance); sources = one row per member."""
    live = [m for m in members if m.quality_label != "rejected"] or list(members)
    lead = min(live, key=lambda m: (_SUBSTANCE_RANK.get(m.substance, 3), m.publisher_tier, -m.importance, m.published_at))
    sources = [
        {
            "item_id": m.id, "publisher_id": m.publisher_id, "publisher_name": m.publisher_name,
            "tier": m.publisher_tier, "url": m.url, "published_at": m.published_at.isoformat(),
            "substance": m.substance, "quality_label": m.quality_label,
        }
        for m in sorted(live, key=lambda m: (m.publisher_tier, m.published_at))
    ]
    return story.model_copy(update={"lead_item_id": lead.id, "title": lead.title, "sources": sources})


def default_now() -> datetime:
    return datetime.now(UTC)


__all__: Sequence[str] = ["NewsPipeline", "PipelineStats"]
