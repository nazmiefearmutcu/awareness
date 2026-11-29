"""First-run ordering: collectors that read the SEC ticker list wait for its first run."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest

from awareness.markets.calendar.filings import SecFilingsCollector
from awareness.markets.calendar.sec_earnings import SecEarningsCollector
from awareness.markets.calendar.sec_ipo import SecIpoCollector
from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.config import MarketsSettings
from awareness.markets.health import HealthTracker
from awareness.markets.news.feeds import GoogleNewsCollector
from awareness.markets.ref.sec_tickers import COLLECTOR_NAME as SEC_TICKERS
from awareness.markets.ref.sec_tickers import SecTickersCollector
from awareness.markets.scheduler import MarketsRunner
from awareness.markets.sentiment.insider import InsiderForm4Collector
from awareness.markets.store import MarketsStore


@dataclass
class FakeCollector:
    name: str
    order: list[str]
    after: tuple[str, ...] = ()
    interval_s: int = 3600
    lock_group: str | None = None
    delay: float = 0.0
    fail: bool = False
    block: asyncio.Event | None = None

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        self.order.append(self.name)
        if self.block is not None:
            await self.block.wait()
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("provider down")
        return CollectorResult(items=1)


def _ctx(settings: MarketsSettings, store: MarketsStore) -> CollectorContext:
    return CollectorContext(settings=settings, store=store, http=None, registry=None)  # type: ignore[arg-type]


async def _no_sleep(seconds: float) -> None:
    await asyncio.sleep(0)


async def _until(condition: Callable[[], bool], timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        if loop.time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


def _waiting(runner: MarketsRunner, name: str) -> list[str]:
    return next(c["waiting_for"] for c in runner.status()["collectors"] if c["name"] == name)


def _make_runner(ctx: CollectorContext, collectors: list[FakeCollector], **kwargs: Any) -> MarketsRunner:
    return MarketsRunner(ctx, collectors, maintenance=False, sleep=_no_sleep, **kwargs)  # type: ignore[arg-type]


def test_dependency_runs_first_and_waiting_is_reported(markets_settings: MarketsSettings, store: MarketsStore) -> None:
    order: list[str] = []
    dep = FakeCollector("a.dep", order, after=("z.ref",))
    ref = FakeCollector("z.ref", order, delay=0.05)

    async def go() -> None:
        runner = _make_runner(_ctx(markets_settings, store), [dep, ref])
        await runner.start()
        try:
            await _until(lambda: "z.ref" in order)
            assert _waiting(runner, "a.dep") == ["z.ref"]
            await _until(lambda: "a.dep" in order)
            await _until(lambda: _waiting(runner, "a.dep") == [])
        finally:
            await runner.stop()

    asyncio.run(go())
    assert order == ["z.ref", "a.dep"]


def test_dependency_current_from_previous_process_is_not_waited_for(
    markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    # A healthy row from an earlier process means the ref file is already on disk: no wait, no re-run.
    HealthTracker(store).ok("z.ref", 1, 3600)
    order: list[str] = []
    dep = FakeCollector("a.dep", order, after=("z.ref",))
    ref = FakeCollector("z.ref", order)

    async def go() -> None:
        runner = _make_runner(_ctx(markets_settings, store), [dep, ref])
        await runner.start()
        try:
            await _until(lambda: "a.dep" in order)
        finally:
            await runner.stop()

    asyncio.run(go())
    assert order == ["a.dep"]


def test_dependency_failure_still_releases_dependent(markets_settings: MarketsSettings, store: MarketsStore) -> None:
    order: list[str] = []
    dep = FakeCollector("a.dep", order, after=("z.ref",))
    ref = FakeCollector("z.ref", order, fail=True)

    async def go() -> None:
        runner = _make_runner(_ctx(markets_settings, store), [dep, ref])
        await runner.start()
        try:
            await _until(lambda: "a.dep" in order)
        finally:
            await runner.stop()

    asyncio.run(go())
    assert order == ["z.ref", "a.dep"]
    health = store.get_health("z.ref")
    assert health is not None and "provider down" in (health.last_error or "")


def test_dependency_wait_is_bounded(
    markets_settings: MarketsSettings, store: MarketsStore, caplog: pytest.LogCaptureFixture
) -> None:
    order: list[str] = []
    dep = FakeCollector("a.dep", order, after=("z.ref",))
    ref = FakeCollector("z.ref", order, block=asyncio.Event())  # never finishes

    async def go() -> None:
        runner = _make_runner(_ctx(markets_settings, store), [dep, ref], dependency_wait_s=0.1)
        await runner.start()
        try:
            await _until(lambda: "a.dep" in order)
        finally:
            await runner.stop()

    with caplog.at_level(logging.WARNING, logger="awareness.markets.scheduler"):
        asyncio.run(go())
    assert "a.dep" in order
    assert any("z.ref" in record.getMessage() for record in caplog.records)


def test_trigger_ends_dependency_wait(markets_settings: MarketsSettings, store: MarketsStore) -> None:
    order: list[str] = []
    dep = FakeCollector("a.dep", order, after=("z.ref",))
    ref = FakeCollector("z.ref", order, block=asyncio.Event())  # never finishes

    async def go() -> None:
        runner = _make_runner(_ctx(markets_settings, store), [dep, ref])
        await runner.start()
        try:
            await _until(lambda: _waiting(runner, "a.dep") == ["z.ref"])
            assert runner.trigger("a.dep")
            await _until(lambda: "a.dep" in order)
        finally:
            await runner.stop()

    asyncio.run(go())
    assert order == ["z.ref", "a.dep"]


def test_unregistered_dependency_does_not_wait(markets_settings: MarketsSettings, store: MarketsStore) -> None:
    order: list[str] = []
    dep = FakeCollector("a.dep", order, after=("not.registered",))

    async def go() -> None:
        runner = _make_runner(_ctx(markets_settings, store), [dep])
        await runner.start()
        try:
            await _until(lambda: "a.dep" in order)
            assert _waiting(runner, "a.dep") == []
        finally:
            await runner.stop()

    asyncio.run(go())
    assert order == ["a.dep"]


def test_production_collectors_declare_the_sec_ticker_dependency() -> None:
    assert SecTickersCollector.name == "ref.sec_tickers" == SEC_TICKERS
    for cls in (SecEarningsCollector, SecFilingsCollector, SecIpoCollector, GoogleNewsCollector, InsiderForm4Collector):
        assert SEC_TICKERS in cls.after, cls.__name__
