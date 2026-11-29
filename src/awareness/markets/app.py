"""``awareness-markets`` — the showme-facing service (API + collector runner, one process).

Run: ``awareness-markets`` or ``python -m awareness.markets.app`` (127.0.0.1:8086 by default,
``AW_MARKETS_HOST`` / ``AW_MARKETS_PORT`` to change). The runner starts automatically unless
``AW_MARKETS_AUTOSTART_RUNNER=false``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI

from awareness.markets import __version__
from awareness.markets.api import MarketsAPI, create_markets_router
from awareness.markets.collectors.base import Collector, CollectorContext
from awareness.markets.config import MarketsSettings, get_markets_settings
from awareness.markets.errtext import short_error
from awareness.markets.http import Fetcher
from awareness.markets.scheduler import MarketsRunner, default_collectors
from awareness.markets.sources.registry import PublisherRegistry
from awareness.markets.store import MarketsStore

log = logging.getLogger("awareness.markets.app")


def _log_start_failure(task: asyncio.Task[None]) -> None:
    """Log a runner start that raised: the API keeps answering, so nothing else would show it.

    Why: the start runs as a background task, so its exception is otherwise only seen on shutdown.
    """
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("markets runner failed to start", exc_info=exc)


class MarketsService:
    """Owns store, registry, fetcher, pipeline and runner for one process."""

    def __init__(self, settings: MarketsSettings, *, collectors: Sequence[Collector] | None = None) -> None:
        self.settings = settings
        self.store = MarketsStore(settings.store_path)
        self.registry = PublisherRegistry.load(settings.config_file("publishers.yaml"))
        self.fetcher = Fetcher(settings, self.store)
        self.pipeline: Any = None
        self.pipeline_error: str | None = None
        self._pipeline_started = False  # set when start_runner() begins; tells "building" from "off"
        self._collectors = collectors
        self.runner: MarketsRunner | None = None
        self._recluster_task: asyncio.Task[None] | None = None
        self._warm_task: asyncio.Task[None] | None = None
        self.store.ensure_watchlist(settings.watchlist)

    def build_pipeline(self) -> None:
        try:
            from awareness.markets.news.pipeline import NewsPipeline

            self.pipeline = NewsPipeline.build(
                settings=self.settings, store=self.store, registry=self.registry, fetcher=self.fetcher
            )
        except Exception as exc:  # news collectors will fail loudly and report health
            self.pipeline_error = short_error(exc)
            log.error("news pipeline unavailable: %s", self.pipeline_error)

    def context(self) -> CollectorContext:
        return CollectorContext(
            settings=self.settings,
            store=self.store,
            http=self.fetcher,
            registry=self.registry,
            pipeline=self.pipeline,
            now=lambda: datetime.now(UTC),
        )

    async def _warm_sessions(self) -> None:
        """Pre-load exchange calendars so the first /calendar/sessions call after a restart is fast."""
        try:
            from awareness.markets.calendar import sessions

            ready = await asyncio.to_thread(sessions.warm_calendars)
            log.info("exchange calendars warmed: %d", ready)
        except Exception as exc:  # warm-up only
            log.warning("exchange calendar warm-up failed: %s", exc)

    def prune_stale_health(self) -> None:
        """Drop health rows of feeds / Google News queries that are no longer configured."""
        try:
            from awareness.markets.health import HealthTracker

            removed = HealthTracker(self.store).prune_unknown(
                feed_ids={feed.id for _pub, feed in self.registry.feeds()},
                gnews_symbols={s.upper() for s in (self.store.get_watchlist() or self.settings.watchlist)},
            )
            if removed:
                log.info("pruned %d stale health rows (e.g. %s)", len(removed), ", ".join(removed[:5]))
        except Exception as exc:  # maintenance only
            log.warning("health pruning failed: %s", exc)

    def nlp_status(self) -> dict[str, Any]:
        """Which NLP backends are actually running, for /health, /status and /healthz.

        Never triggers a model load (a status read must not download the embedder). Pipeline attributes
        are read with getattr because tests substitute fake pipelines.
        """
        pipeline = self.pipeline
        if pipeline is not None:
            pipeline_state = "ready"
        elif self.pipeline_error is not None:
            pipeline_state = "unavailable"
        elif self._pipeline_started:
            pipeline_state = "building"
        else:
            pipeline_state = "off"

        requested = self.settings.sentiment_backend
        scorer = getattr(pipeline, "scorer", None)
        active = scorer.model if scorer is not None else None
        fallback = requested != "lexicon" and active is not None and active.startswith("lexicon:")
        fallback_reason = getattr(scorer, "fallback_reason", None) if fallback else None

        learned_models = getattr(pipeline, "learned", None)
        # Same condition as news/pipeline.py _learned_models: an empty EMBED_MODEL disables ML.
        embed_model = self.settings.embed_model if (self.settings.ml_enabled and self.settings.embed_model) else None
        if pipeline is None:
            learned: dict[str, Any] = {"state": "not_loaded", "model": None, "embed_model": embed_model, "error": None}
        elif learned_models is None:
            learned = {"state": "disabled", "model": None, "embed_model": embed_model, "error": None}
        else:
            learned = dict(learned_models.status)

        reasons: list[dict[str, str]] = []
        if pipeline_state == "unavailable":
            reasons.append({"code": "pipeline_unavailable", "message": f"news pipeline unavailable: {self.pipeline_error}"})
        if fallback:
            reasons.append({
                "code": "sentiment_fallback",
                "message": f"sentiment from lexicon fallback: FinBERT not loaded ({fallback_reason or 'reason not recorded'})",
            })
        if learned["state"] == "unavailable":
            reasons.append({"code": "learned_unavailable", "message": f"learned relevance models unavailable: {learned['error'] or 'reason not recorded'}"})

        return {
            "pipeline": pipeline_state,
            "pipeline_error": self.pipeline_error,
            "sentiment": {
                "requested": requested,
                "active": active if pipeline is not None else None,
                "fallback": fallback,
                "fallback_reason": fallback_reason,
            },
            "learned": learned,
            "degraded": bool(reasons),
            "reasons": reasons,
        }

    async def start_runner(self) -> None:
        self._pipeline_started = True
        await asyncio.to_thread(self.prune_stale_health)
        self._warm_task = asyncio.create_task(self._warm_sessions())
        if self.pipeline is None and self.pipeline_error is None:
            await asyncio.to_thread(self.build_pipeline)  # FinBERT load must not block HTTP
        collectors = list(self._collectors) if self._collectors is not None else default_collectors(self.settings)
        self.runner = MarketsRunner(self.context(), collectors)
        await self.runner.start()
        if self.pipeline is not None and hasattr(self.pipeline, "recluster"):
            self._recluster_task = asyncio.create_task(self._recluster_once())

    def _static_config_changed(self) -> list[str]:
        """Collectors whose static config changed since their last run (forced once at startup)."""
        import hashlib

        watched = {
            "econ.central_banks": ["central_banks.yaml"],
            "econ.forexfactory": ["econ_importance.yaml"],
        }
        due: list[str] = []
        for collector, files in watched.items():
            digest = hashlib.sha256()
            for name in files:
                path = self.settings.config_file(name)
                if path.exists():
                    digest.update(path.read_bytes())
            key = f"config.hash:{collector}"
            if self.store.kv_get(key) != digest.hexdigest():
                self.store.kv_set(key, digest.hexdigest())
                due.append(collector)
        return due

    async def _recluster_once(self) -> None:
        try:
            from awareness.markets.news.pipeline import NLP_VERSION

            if self.store.kv_get("nlp_version") != NLP_VERSION and hasattr(self.pipeline, "reenrich"):
                count = await self.pipeline.reenrich(hours=36)  # default views show the last day or two
                self.store.kv_set("nlp_version", NLP_VERSION)
                log.info("startup re-enrichment: %d items follow NLP %s", count, NLP_VERSION)
            changed = await self.pipeline.recluster()
            log.info("startup recluster changed %d items", changed)
            try:
                from awareness.markets.calendar.economic import reclassify_stored

                fixed = await asyncio.to_thread(reclassify_stored, self.store, datetime.now(UTC))
                if fixed:
                    log.info("reclassified %d stored economic events", fixed)
            except Exception as exc:  # maintenance only
                log.warning("econ reclassify failed: %s", exc)
            if self.runner is not None:
                for name in self._static_config_changed():
                    self.runner.trigger(name)
                    log.info("static config changed: %s triggered", name)
        except Exception as exc:  # never block the service on maintenance
            log.warning("startup maintenance failed: %s", exc)

    async def close(self) -> None:
        if self._warm_task is not None and not self._warm_task.done():
            self._warm_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._warm_task
        if self._recluster_task is not None and not self._recluster_task.done():
            self._recluster_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(self._recluster_task, timeout=30)
        if self.runner is not None:
            await self.runner.stop()
        await self.fetcher.aclose()
        self.store.close()


def create_app(
    settings: MarketsSettings | None = None,
    *,
    start_runner: bool | None = None,
    collectors: Sequence[Collector] | None = None,
) -> FastAPI:
    settings = settings or get_markets_settings()
    holder: dict[str, MarketsService] = {}

    def service() -> MarketsService:
        if "svc" not in holder:
            holder["svc"] = MarketsService(settings, collectors=collectors)
        return holder["svc"]

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        svc = service()
        run = settings.autostart_runner if start_runner is None else start_runner
        starter: asyncio.Task[None] | None = None
        if run:
            starter = asyncio.create_task(svc.start_runner())  # API answers while models load
            starter.add_done_callback(_log_start_failure)
        try:
            yield
        finally:
            if starter is not None and not starter.done():
                starter.cancel()
            await svc.close()
            holder.pop("svc", None)

    app = FastAPI(
        title="Awareness Markets",
        version=__version__,
        description="Sourced news, sentiment, economic & corporate calendars for showme.",
        lifespan=lifespan,
    )
    api = MarketsAPI(
        settings=settings,
        get_store=lambda: service().store,
        get_registry=lambda: service().registry,
        get_runner=lambda: service().runner,
        get_fetcher=lambda: service().fetcher,
        get_nlp_status=lambda: service().nlp_status(),
    )
    app.include_router(create_markets_router(api))

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        svc = service()
        return {
            "ok": True,
            "service": "awareness-markets",
            "version": __version__,
            "runner": bool(svc.runner and svc.runner.running),
            "pipeline": svc.pipeline is not None,
            "pipeline_error": svc.pipeline_error,
            "nlp_degraded": svc.nlp_status()["degraded"],
        }

    return app


def run(argv: Sequence[str] | None = None) -> None:
    import uvicorn

    parser = argparse.ArgumentParser(prog="awareness-markets", description=__doc__)
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--no-runner", action="store_true", help="serve the API without collecting")
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args(argv)
    settings = get_markets_settings()
    host = args.host or settings.host
    if host not in {"127.0.0.1", "localhost", "::1"} and not settings.api_key:
        raise SystemExit(
            f"refusing to bind {host} without AW_MARKETS_API_KEY: POST endpoints would be open to the network"
        )
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    app = create_app(settings, start_runner=False if args.no_runner else None)
    uvicorn.run(
        app,
        host=host,
        port=args.port or settings.port,
        log_level=args.log_level,
        access_log=False,
    )


if __name__ == "__main__":
    run()
