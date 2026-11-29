"""MarketsRunner — runs every collector on its cadence inside the API process.

* One asyncio task per collector; collectors sharing a ``lock_group`` never run
  concurrently (e.g. all economic-calendar collectors merge into the same rows).
* Restart-friendly: the first run waits until ``last_ok_at + interval`` from the
  stored health row, so restarting the service does not hammer providers.
* Failures are recorded in provider health and retried with exponential backoff
  (capped at the collector interval and 30 minutes); one failing collector never
  affects the others.
* A daily maintenance job prunes news older than ``news_retention_days``.
* A collector may declare ``after`` (collector names): its first run waits until those have finished their
  first run, so a collector that reads a file another collector writes (the SEC ticker list) does not run
  against an empty cache on a fresh install. The wait is bounded by ``dependency_wait_s``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from awareness.markets.collectors.base import Collector, CollectorContext, CollectorResult
from awareness.markets.health import HealthTracker

log = logging.getLogger(__name__)

MAX_BACKOFF_S = 1800
# Longest a collector waits for the first runs of the collectors in its ``after``; then it runs anyway.
DEPENDENCY_WAIT_S = 600


@dataclass
class CollectorState:
    name: str
    interval_s: int
    lock_group: str | None
    running: bool = False
    next_run_at: datetime | None = None
    last_started_at: datetime | None = None
    last_finished_at: datetime | None = None
    last_items: int | None = None
    last_error: str | None = None
    last_notes: list[str] = field(default_factory=list)
    failures: int = 0
    runs: int = 0
    waiting_for: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        def iso(value: datetime | None) -> str | None:
            return value.isoformat() if value else None

        return {
            "name": self.name,
            "interval_s": self.interval_s,
            "lock_group": self.lock_group,
            "running": self.running,
            "next_run_at": iso(self.next_run_at),
            "last_started_at": iso(self.last_started_at),
            "last_finished_at": iso(self.last_finished_at),
            "last_items": self.last_items,
            "last_error": self.last_error,
            "last_notes": self.last_notes,
            "failures": self.failures,
            "runs": self.runs,
            "waiting_for": list(self.waiting_for),
        }


class MarketsRunner:
    def __init__(
        self,
        ctx: CollectorContext,
        collectors: Sequence[Collector],
        *,
        now: Callable[[], datetime] | None = None,
        sleep: Callable[[float], Any] = asyncio.sleep,
        timeout_s: Callable[[Collector], float] | None = None,
        maintenance: bool = True,
        dependency_wait_s: float = DEPENDENCY_WAIT_S,
    ) -> None:
        names = [c.name for c in collectors]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate collector names: {names}")
        self.ctx = ctx
        self.collectors = {c.name: c for c in collectors}
        self._check_dependency_cycles()
        self.health = HealthTracker(ctx.store, now=now)
        self._now = now or (lambda: datetime.now(UTC))
        self._sleep = sleep
        self._dependency_wait_s = dependency_wait_s
        self._first_done: dict[str, asyncio.Event] = {}
        # Collectors that succeeded in this process, and dependents that started before a dependency succeeded.
        self._succeeded: set[str] = set()
        self._rerun_after: dict[str, set[str]] = {}
        self._timeout_s = timeout_s or (
            lambda c: float(getattr(c, "timeout_s", None) or max(90, min(1200, c.interval_s)))
        )
        self._locks: dict[str, asyncio.Lock] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._wakeups: dict[str, asyncio.Event] = {}
        self._maintenance = maintenance
        self.state = {
            c.name: CollectorState(name=c.name, interval_s=c.interval_s, lock_group=c.lock_group)
            for c in collectors
        }
        self.started_at: datetime | None = None

    # ── lifecycle ─────────────────────────────────────────────────────────

    @property
    def running(self) -> bool:
        return any(not t.done() for t in self._tasks)

    async def start(self) -> None:
        if self.running:
            return
        self.started_at = self._now()
        # Create every event before any loop task runs, so a dependency is never missing from the map.
        for name in self.collectors:
            self._wakeups[name] = asyncio.Event()
            self._first_done[name] = asyncio.Event()
        # Dependencies start first, so a dependent waits only for the download itself, not for the
        # alphabetical stagger ahead of it.
        needed = {dep for c in self.collectors.values() for dep in getattr(c, "after", ()) if dep in self.collectors}
        ordered = sorted(n for n in self.collectors if n in needed) + sorted(n for n in self.collectors if n not in needed)
        for index, name in enumerate(ordered):
            self._tasks.append(asyncio.create_task(self._loop(name, stagger=index * 1.5), name=f"markets:{name}"))
        if self._maintenance:
            self._tasks.append(asyncio.create_task(self._maintenance_loop(), name="markets:maintenance"))
        log.info("markets runner started with %d collectors", len(self.collectors))

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()
        log.info("markets runner stopped")

    def trigger(self, name: str) -> bool:
        """Ask a collector to run now (returns False for an unknown name)."""
        event = self._wakeups.get(name)
        if name not in self.collectors:
            return False
        self.state[name].next_run_at = self._now()
        if event is not None:
            event.set()
        return True

    def status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "collectors": [self.state[name].to_dict() for name in sorted(self.state)],
        }

    # ── execution ─────────────────────────────────────────────────────────

    def _initial_due(self, collector: Collector) -> datetime:
        now = self._now()
        health = self.ctx.store.get_health(collector.name)
        if health is not None and health.last_ok_at is not None and health.consecutive_failures == 0:
            due = health.last_ok_at + timedelta(seconds=collector.interval_s)
            return max(now, due)
        return now

    async def run_once(self, name: str) -> CollectorResult:
        """Run a collector immediately (honours its lock group); records health."""
        collector = self.collectors[name]
        state = self.state[name]
        lock = self._locks.setdefault(collector.lock_group, asyncio.Lock()) if collector.lock_group else None
        if lock is not None:
            await lock.acquire()
        state.running = True
        state.last_started_at = self._now()
        self.health.attempt(name, collector.interval_s)
        timeout = self._timeout_s(collector)
        try:
            result = await asyncio.wait_for(collector.run(self.ctx), timeout=timeout)
        except Exception as exc:
            state.failures += 1
            if isinstance(exc, TimeoutError) and not str(exc):
                state.last_error = f"TimeoutError: run exceeded the collector time limit of {int(timeout)} s"
            else:
                state.last_error = f"{type(exc).__name__}: {exc}"[:500]
            self.health.error(name, state.last_error, collector.interval_s)
            log.warning("collector %s failed: %s", name, state.last_error)
            raise
        else:
            state.failures = 0
            state.last_error = None
            state.last_items = result.items
            state.last_notes = list(result.notes)[:10]
            self.health.ok(name, result.items, collector.interval_s)
            return result
        finally:
            state.running = False
            state.runs += 1
            state.last_finished_at = self._now()
            if lock is not None:
                lock.release()

    def _next_delay(self, collector: Collector, failed: bool) -> float:
        if not failed:
            jitter = random.uniform(0, min(30.0, collector.interval_s * 0.05))  # noqa: S311
            return collector.interval_s + jitter
        failures = self.state[collector.name].failures
        backoff = min(float(MAX_BACKOFF_S), float(collector.interval_s), 30.0 * (2 ** min(failures, 8)))
        return max(15.0, backoff)

    async def _wait_until(self, name: str, when: datetime) -> None:
        event = self._wakeups[name]
        while True:
            remaining = (when - self._now()).total_seconds()
            if remaining <= 0 or event.is_set():
                event.clear()
                return
            try:
                await asyncio.wait_for(event.wait(), timeout=min(remaining, 60.0))
            except TimeoutError:
                continue

    def _check_dependency_cycles(self) -> None:
        """Reject a cycle among registered ``after`` edges: no order could satisfy it (a wait would only time out)."""
        graph = {
            name: [dep for dep in getattr(c, "after", ()) if dep in self.collectors and dep != name]
            for name, c in self.collectors.items()
        }
        done: set[str] = set()
        path: list[str] = []

        def visit(node: str) -> None:
            path.append(node)
            for dep in graph[node]:
                if dep in path:
                    cycle = path[path.index(dep):] + [dep]
                    raise ValueError("collector dependency cycle: " + " -> ".join(cycle))
                if dep not in done:
                    visit(dep)
            path.pop()
            done.add(node)

        for name in sorted(graph):
            if name not in done:
                visit(name)

    def _is_current(self, name: str) -> bool:
        """True when a collector's stored data is still fresh; a failing health read counts as not current."""
        try:
            return self._initial_due(self.collectors[name]) > self._now()
        except Exception:
            log.exception("could not read stored health for %s", name)
            return False

    async def _await_dependencies(self, name: str) -> None:
        """Hold a collector's first run until the collectors in its ``after`` have finished theirs.

        Why: on a fresh install a collector that reads another collector's output would run against an empty
        cache and record a success. Bounded by ``dependency_wait_s``, and a manual trigger ends the wait.
        Whatever the outcome, a dependency that has not succeeded gets this collector queued for a re-run.
        """
        try:
            await self._wait_for_dependencies(name)
        finally:
            self._note_unmet_dependencies(name)

    def _note_unmet_dependencies(self, name: str) -> None:
        """Remember dependents that started their first run without a successful dependency.

        Why: a dependency's failed first attempt still releases its dependents, which then read an empty cache.
        When the dependency later succeeds, those dependents are run again (see ``_rerun_dependents``).
        """
        for dep in getattr(self.collectors[name], "after", ()):
            if dep == name or dep not in self.collectors:
                continue
            if dep in self._succeeded or self._is_current(dep):
                continue
            self._rerun_after.setdefault(dep, set()).add(name)

    def _rerun_dependents(self, name: str) -> None:
        """Queue a re-run of every dependent that ran before ``name`` had succeeded."""
        for dependent in sorted(self._rerun_after.pop(name, set())):
            log.info("collector %s succeeded; re-running %s, which ran without it", name, dependent)
            self.trigger(dependent)

    async def _wait_for_dependencies(self, name: str) -> None:
        collector = self.collectors[name]
        state = self.state[name]
        pending = sorted(
            dep for dep in getattr(collector, "after", ())
            if dep != name and dep in self._first_done and not self._first_done[dep].is_set()
            and not self._is_current(dep)
        )
        if not pending:
            return
        state.waiting_for = pending
        deps_done = asyncio.ensure_future(asyncio.gather(*(self._first_done[dep].wait() for dep in pending)))
        woken = asyncio.ensure_future(self._wakeups[name].wait())
        try:
            done, _ = await asyncio.wait(
                {deps_done, woken}, timeout=self._dependency_wait_s, return_when=asyncio.FIRST_COMPLETED
            )
            if not done:
                log.warning(
                    "collector %s runs before its dependencies finished: %s (waited %d s)",
                    name, ", ".join(pending), int(self._dependency_wait_s),
                )
        finally:
            for task in (deps_done, woken):
                task.cancel()
            for task in (deps_done, woken):
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            state.waiting_for = []

    async def _loop(self, name: str, *, stagger: float) -> None:
        collector = self.collectors[name]
        state = self.state[name]
        try:
            try:
                state.next_run_at = self._initial_due(collector)
            except Exception:
                # A stored-health read that fails must not kill the loop: run now instead.
                log.exception("could not read stored health for %s; running now", name)
                state.next_run_at = self._now()
            if state.next_run_at > self._now():
                self._succeeded.add(name)  # stored data is still fresh: nothing to wait for
                self._first_done[name].set()
            if stagger:
                await self._sleep(stagger)
            await self._await_dependencies(name)
            while True:
                assert state.next_run_at is not None
                await self._wait_until(name, state.next_run_at)
                failed = False
                try:
                    await self.run_once(name)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    failed = True
                if not failed:
                    self._succeeded.add(name)
                    self._rerun_dependents(name)
                self._first_done[name].set()
                state.next_run_at = self._now() + timedelta(seconds=self._next_delay(collector, failed))
        finally:
            # Dependents must never wait on a loop that is gone; they are being cancelled too on shutdown.
            self._first_done[name].set()

    async def _maintenance_loop(self) -> None:
        await self._sleep(120)
        while True:
            try:
                cutoff = self._now() - timedelta(days=self.ctx.settings.news_retention_days)
                removed = await asyncio.to_thread(self.ctx.store.prune_news, cutoff)
                if removed:
                    log.info("pruned %d news items older than %s", removed, cutoff.date())
                now = self._now()
                social = await asyncio.to_thread(
                    self.ctx.store.prune_indicators, "social.", now - timedelta(days=7), keep_daily=True
                )
                tone = await asyncio.to_thread(self.ctx.store.prune_indicators, "gdelt.tone:", now - timedelta(days=90))
                if social or tone:
                    log.info("pruned indicators: social=%d gdelt=%d", social, tone)
            except Exception as exc:
                log.warning("maintenance failed: %s", exc)
            await self._sleep(24 * 3600)


V2_FACTORIES: list[tuple[str, str]] = [
    # economic calendar v2
    ("awareness.markets.calendar.mql5", "Mql5CalendarCollector"),
    ("awareness.markets.calendar.official_us", "CensusIndicatorsCollector"),
    ("awareness.markets.calendar.fred_calendar", "FredReleaseCalendarCollector"),
    ("awareness.markets.calendar.official_us", "UsActualsCollector"),
    ("awareness.markets.calendar.kalshi", "KalshiExpectationsCollector"),
    ("awareness.markets.calendar.econ_reconcile", "EconReconcileCollector"),
    # corporate calendar v2
    ("awareness.markets.calendar.zacks", "ZacksEarningsCollector"),
    ("awareness.markets.calendar.zacks_actions", "ZacksCorporateActionsCollector"),
    ("awareness.markets.calendar.yahoo", "YahooCorporateCollector"),
    ("awareness.markets.calendar.sec_earnings", "SecEarningsCollector"),
    ("awareness.markets.calendar.keyed", "AlphaVantageCalendarCollector"),
    ("awareness.markets.calendar.keyed", "FinnhubCalendarCollector"),
    ("awareness.markets.calendar.sec_ipo", "SecIpoCollector"),
    ("awareness.markets.calendar.corp_reconcile", "CorpReconcileCollector"),
    # sentiment v2
    ("awareness.markets.sentiment.options", "CboeOptionsCollector"),
    ("awareness.markets.sentiment.macro_risk", "MacroRiskCollector"),
    ("awareness.markets.sentiment.positioning", "CftcCotCollector"),
    ("awareness.markets.sentiment.positioning", "FinraShortVolumeCollector"),
    ("awareness.markets.sentiment.crypto_derivs", "CryptoDerivativesCollector"),
    # StockTwitsCollector is not scheduled: StockTwits answers the honest client with a Cloudflare challenge
    # (verified 2026-11-29); it stays in the code for when that changes, and is never worked around.
    ("awareness.markets.sentiment.social", "TradestieCollector"),
    ("awareness.markets.sentiment.social", "WikipediaAttentionCollector"),
    ("awareness.markets.sentiment.insider", "InsiderForm4Collector"),
]


def default_collectors(settings: Any = None) -> list[Collector]:
    """Every production collector. Imports are local so a broken module is reported, not fatal.

    A collector class may define ``enabled(settings) -> bool`` (e.g. an optional-key provider); it is
    skipped when that returns False. v2 modules that are not present yet are skipped quietly.
    """
    factories: list[tuple[str, str]] = [
        ("awareness.markets.ref.sec_tickers", "SecTickersCollector"),
        ("awareness.markets.news.feeds", "FeedCollector"),
        ("awareness.markets.news.feeds", "GoogleNewsCollector"),
        ("awareness.markets.calendar.economic", "NasdaqEconCollector"),
        ("awareness.markets.calendar.economic", "ForexFactoryCollector"),
        ("awareness.markets.calendar.economic", "BeaCollector"),
        ("awareness.markets.calendar.central_banks", "CentralBankCollector"),
        ("awareness.markets.calendar.corporate", "NasdaqCorporateCollector"),
        ("awareness.markets.calendar.filings", "SecFilingsCollector"),
        ("awareness.markets.calendar.kap", "KapDisclosuresCollector"),
        ("awareness.markets.calendar.kap", "KapExpectedReportsCollector"),
        ("awareness.markets.calendar.holidays", "NagerHolidayCollector"),
        ("awareness.markets.calendar.holidays", "ExchangeHolidayCollector"),
        ("awareness.markets.sentiment.indicators", "CnnFearGreedCollector"),
        ("awareness.markets.sentiment.indicators", "CryptoFearGreedCollector"),
        ("awareness.markets.sentiment.indicators", "CboeVixCollector"),
        ("awareness.markets.sentiment.indicators", "ApeWisdomCollector"),
        ("awareness.markets.sentiment.indicators", "GdeltToneCollector"),
    ]
    import importlib

    out: list[Collector] = []
    v2 = set(V2_FACTORIES)
    for module_name, class_name in [*factories, *V2_FACTORIES]:
        try:
            module = importlib.import_module(module_name)
            cls = getattr(module, class_name)
        except ModuleNotFoundError as exc:
            if (module_name, class_name) in v2 and exc.name == module_name:
                log.debug("collector module %s not present", module_name)
                continue
            log.error("collector %s.%s unavailable: %s", module_name, class_name, exc)
            continue
        except Exception as exc:
            log.error("collector %s.%s unavailable: %s", module_name, class_name, exc)
            continue
        enabled = getattr(cls, "enabled", None)
        if settings is not None and callable(enabled):
            try:
                if not enabled(settings):
                    log.info("collector %s.%s disabled by settings", module_name, class_name)
                    continue
            except Exception as exc:
                log.error("collector %s.%s enabled() failed: %s", module_name, class_name, exc)
                continue
        try:
            out.append(cls())
        except Exception as exc:
            log.error("collector %s.%s could not be created: %s", module_name, class_name, exc)
    return out
