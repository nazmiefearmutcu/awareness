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
from awareness.markets.news.feeds import FeedCollector, GoogleNewsCollector
from awareness.markets.ref.sec_tickers import COLLECTOR_NAME as SEC_TICKERS
from awareness.markets.ref.sec_tickers import SecTickersCollector
from awareness.markets.scheduler import MarketsRunner, default_collectors
from awareness.markets.sentiment.insider import InsiderForm4Collector
from awareness.markets.store import MarketsStore


@dataclass
class FakeCollector:
    """Records ``<name>:start`` and ``<name>:end`` so tests can prove what finished before what."""

    name: str
    order: list[str]
    after: tuple[str, ...] = ()
    interval_s: int = 3600
    lock_group: str | None = None
    delay: float = 0.0
    fail: bool = False
    block: asyncio.Event | None = None

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        self.order.append(f"{self.name}:start")
        try:
            if self.block is not None:
                await self.block.wait()
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.fail:
                raise RuntimeError("provider down")
            return CollectorResult(items=1)
        finally:
            self.order.append(f"{self.name}:end")


def _starts(order: list[str]) -> list[str]:
    return [entry.removesuffix(":start") for entry in order if entry.endswith(":start")]


def _ctx(settings: MarketsSettings, store: MarketsStore) -> CollectorContext:
    return CollectorContext(settings=settings, store=store, http=None, registry=None)  # type: ignore[arg-type]


async def _no_sleep(seconds: float) -> None:
    await asyncio.sleep(0)


async def _until(condition: Callable[[], bool], within_s: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + within_s
    while not condition():
        if loop.time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


def _waiting(runner: MarketsRunner, name: str) -> list[str]:
    return next(c["waiting_for"] for c in runner.status()["collectors"] if c["name"] == name)


def _make_runner(ctx: CollectorContext, collectors: list[FakeCollector], **kwargs: Any) -> MarketsRunner:
    return MarketsRunner(ctx, collectors, maintenance=False, sleep=_no_sleep, **kwargs)  # type: ignore[arg-type]


def test_dependency_finishes_before_dependent_starts(markets_settings: MarketsSettings, store: MarketsStore) -> None:
    order: list[str] = []
    dep = FakeCollector("a.dep", order, after=("z.ref",))
    ref = FakeCollector("z.ref", order, delay=0.05)

    async def go() -> None:
        runner = _make_runner(_ctx(markets_settings, store), [dep, ref])
        await runner.start()
        try:
            await _until(lambda: "z.ref:start" in order)
            assert _waiting(runner, "a.dep") == ["z.ref"]
            await _until(lambda: "a.dep:start" in order)
            await _until(lambda: _waiting(runner, "a.dep") == [])
        finally:
            await runner.stop()

    asyncio.run(go())
    assert order.index("a.dep:start") > order.index("z.ref:end")


def test_dependency_starts_first_in_the_stagger_order(markets_settings: MarketsSettings, store: MarketsStore) -> None:
    order: list[str] = []
    dep = FakeCollector("a.dep", order, after=("z.ref",))
    other = FakeCollector("b.other", order)
    ref = FakeCollector("z.ref", order)

    async def go() -> None:
        runner = _make_runner(_ctx(markets_settings, store), [dep, other, ref])
        await runner.start()
        try:
            names = [t.get_name() for t in runner._tasks]
            assert names[:1] == ["markets:z.ref"]
            await _until(lambda: len(_starts(order)) == 3)
        finally:
            await runner.stop()

    asyncio.run(go())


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
            await _until(lambda: "a.dep:start" in order)
        finally:
            await runner.stop()

    asyncio.run(go())
    assert _starts(order) == ["a.dep"]


def test_fresh_dependency_is_never_reported_as_waited_for(
    markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    HealthTracker(store).ok("z.ref", 1, 3600)
    order: list[str] = []
    dep = FakeCollector("a.dep", order, after=("z.ref",))
    ref = FakeCollector("z.ref", order)

    async def go() -> None:
        runner = _make_runner(_ctx(markets_settings, store), [dep, ref])
        await runner.start()
        try:
            samples = [_waiting(runner, "a.dep")]
            await asyncio.sleep(0)
            samples.append(_waiting(runner, "a.dep"))
            assert ["z.ref"] not in samples
            await _until(lambda: "a.dep:start" in order)
            assert ["z.ref"] not in [_waiting(runner, "a.dep")]
        finally:
            await runner.stop()

    asyncio.run(go())
    assert _starts(order) == ["a.dep"]


def test_dependency_failure_still_releases_dependent(markets_settings: MarketsSettings, store: MarketsStore) -> None:
    order: list[str] = []
    dep = FakeCollector("a.dep", order, after=("z.ref",))
    ref = FakeCollector("z.ref", order, fail=True)

    async def go() -> None:
        runner = _make_runner(_ctx(markets_settings, store), [dep, ref])
        await runner.start()
        try:
            await _until(lambda: "a.dep:start" in order)
        finally:
            await runner.stop()

    asyncio.run(go())
    assert _starts(order) == ["z.ref", "a.dep"]
    health = store.get_health("z.ref")
    assert health is not None and "provider down" in (health.last_error or "")


def test_dead_dependency_does_not_stall_dependent(
    markets_settings: MarketsSettings, store: MarketsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    dep = FakeCollector("a.dep", order, after=("z.ref",))
    ref = FakeCollector("z.ref", order)

    async def go() -> None:
        runner = _make_runner(_ctx(markets_settings, store), [dep, ref])
        original = runner._initial_due

        def broken_for_ref(collector: Any) -> Any:
            if collector.name == "z.ref":
                raise RuntimeError("health read failed")
            return original(collector)

        monkeypatch.setattr(runner, "_initial_due", broken_for_ref)
        await runner.start()
        try:
            await _until(lambda: "a.dep:start" in order)  # default 600 s wait would time out here
        finally:
            await runner.stop()

    asyncio.run(go())
    assert "z.ref:start" in order and "a.dep:start" in order


def test_stop_while_waiting_leaves_no_helper_tasks(markets_settings: MarketsSettings, store: MarketsStore) -> None:
    order: list[str] = []
    dep = FakeCollector("a.dep", order, after=("z.ref",))
    ref = FakeCollector("z.ref", order, block=asyncio.Event())  # never finishes

    async def go() -> None:
        runner = _make_runner(_ctx(markets_settings, store), [dep, ref])
        await runner.start()
        await _until(lambda: _waiting(runner, "a.dep") == ["z.ref"])
        await runner.stop()
        await asyncio.sleep(0)
        pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
        assert pending == []

    asyncio.run(go())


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
            await _until(lambda: "a.dep:start" in order)
        finally:
            await runner.stop()

    with caplog.at_level(logging.WARNING, logger="awareness.markets.scheduler"):
        asyncio.run(go())
    assert "a.dep:start" in order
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
            await _until(lambda: "a.dep:start" in order)
        finally:
            await runner.stop()

    asyncio.run(go())
    assert _starts(order) == ["z.ref", "a.dep"]


def test_self_dependency_does_not_wait(markets_settings: MarketsSettings, store: MarketsStore) -> None:
    order: list[str] = []
    dep = FakeCollector("a.dep", order, after=("a.dep",))

    async def go() -> None:
        runner = _make_runner(_ctx(markets_settings, store), [dep])
        await runner.start()
        try:
            await _until(lambda: "a.dep:start" in order)
            assert _waiting(runner, "a.dep") == []
        finally:
            await runner.stop()

    asyncio.run(go())


def test_unregistered_dependency_does_not_wait(markets_settings: MarketsSettings, store: MarketsStore) -> None:
    order: list[str] = []
    dep = FakeCollector("a.dep", order, after=("not.registered",))

    async def go() -> None:
        runner = _make_runner(_ctx(markets_settings, store), [dep])
        await runner.start()
        try:
            await _until(lambda: "a.dep:start" in order)
            assert _waiting(runner, "a.dep") == []
        finally:
            await runner.stop()

    asyncio.run(go())
    assert _starts(order) == ["a.dep"]


def test_dependency_cycle_is_rejected(markets_settings: MarketsSettings, store: MarketsStore) -> None:
    order: list[str] = []
    a = FakeCollector("a.dep", order, after=("b.dep",))
    b = FakeCollector("b.dep", order, after=("a.dep",))
    with pytest.raises(ValueError, match="cycle"):
        _make_runner(_ctx(markets_settings, store), [a, b])


def test_production_collectors_declare_the_sec_ticker_dependency() -> None:
    assert SecTickersCollector.name == "ref.sec_tickers" == SEC_TICKERS
    for cls in (
        SecEarningsCollector, SecFilingsCollector, SecIpoCollector, GoogleNewsCollector, InsiderForm4Collector,
        FeedCollector,
    ):
        assert SEC_TICKERS in cls.after, cls.__name__


@dataclass
class FlakyCollector(FakeCollector):
    """Fails its first ``fail_first`` runs, then succeeds."""

    fail_first: int = 1
    calls: int = 0

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        self.calls += 1
        self.fail = self.calls <= self.fail_first
        return await super().run(ctx)


def test_dependent_reruns_after_dependency_succeeds_on_retry(
    markets_settings: MarketsSettings, store: MarketsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    dep = FakeCollector("a.dep", order, after=("z.ref",))
    ref = FlakyCollector("z.ref", order, fail_first=1)

    async def go() -> None:
        runner = _make_runner(_ctx(markets_settings, store), [dep, ref])
        original_delay = runner._next_delay

        def fast_retry(collector: Any, failed: bool) -> float:
            # Only z.ref's retry is shortened; a.dep must come back through the rerun, not through its interval.
            return 0.01 if collector.name == "z.ref" and failed else original_delay(collector, failed)

        monkeypatch.setattr(runner, "_next_delay", fast_retry)
        await runner.start()
        try:
            await _until(lambda: _starts(order).count("a.dep") == 2)
        finally:
            await runner.stop()

    asyncio.run(go())
    assert _starts(order).count("a.dep") == 2
    assert ref.calls == 2


def test_dependent_does_not_rerun_when_dependency_succeeds_first_time(
    markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    order: list[str] = []
    dep = FakeCollector("a.dep", order, after=("z.ref",))
    ref = FakeCollector("z.ref", order)

    async def go() -> None:
        runner = _make_runner(_ctx(markets_settings, store), [dep, ref])
        await runner.start()
        try:
            await _until(lambda: "a.dep:start" in order)
            await asyncio.sleep(0.05)
            assert runner._rerun_after == {}
        finally:
            await runner.stop()

    asyncio.run(go())
    assert _starts(order).count("a.dep") == 1


def test_current_dependency_from_stored_health_does_not_rerun_dependent(
    markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    HealthTracker(store).ok("z.ref", 1, 3600)  # healthy row written by a previous process
    order: list[str] = []
    dep = FakeCollector("a.dep", order, after=("z.ref",))
    ref = FakeCollector("z.ref", order)

    async def go() -> None:
        runner = _make_runner(_ctx(markets_settings, store), [dep, ref])
        await runner.start()
        try:
            await _until(lambda: "a.dep:start" in order)
            await asyncio.sleep(0.05)
            assert runner._rerun_after == {}
        finally:
            await runner.stop()

    asyncio.run(go())
    assert _starts(order).count("a.dep") == 1
    assert "z.ref:start" not in order


def test_default_collectors_construct_a_runner(markets_settings: MarketsSettings, store: MarketsStore) -> None:
    # A cycle or duplicate name among production collectors would only surface here, at service start.
    MarketsRunner(_ctx(markets_settings, store), default_collectors(markets_settings), maintenance=False)
