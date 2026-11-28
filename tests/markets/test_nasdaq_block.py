"""Nasdaq 403 breaker: the first refusal stops the run and pauses both Nasdaq collectors."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from awareness.markets.calendar.corporate import NasdaqCorporateCollector
from awareness.markets.calendar.economic import NasdaqEconCollector
from awareness.markets.calendar.nasdaq_block import BLOCK_KEY, COOLDOWN, NasdaqBlocked
from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import FetchError
from awareness.markets.sources.registry import PublisherRegistry
from awareness.markets.store import MarketsStore

NOW = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)


class RefusingFetcher:
    """Every GET is refused the way Nasdaq's edge refuses this client."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def get(self, url: str, **_: Any) -> Any:
        self.calls.append(url)
        raise FetchError(url, 403, "Access Denied")


def _ctx(settings: MarketsSettings, store: MarketsStore, http: Any, now: datetime) -> CollectorContext:
    ctx = CollectorContext(settings=settings, store=store, http=http, registry=PublisherRegistry([]), now=lambda: now)
    if not hasattr(ctx, "log"):
        ctx.log = logging.getLogger("test")  # type: ignore[attr-defined]
    return ctx


@pytest.mark.parametrize("collector", [NasdaqCorporateCollector, NasdaqEconCollector])
def test_first_403_stops_the_run_and_pauses_the_host(
    collector: type, markets_settings: MarketsSettings, store: MarketsStore
) -> None:
    http = RefusingFetcher()
    with pytest.raises(NasdaqBlocked):
        asyncio.run(collector().run(_ctx(markets_settings, store, http, NOW)))
    assert len(http.calls) == 1  # no hammering after the first refusal
    assert store.kv_get(BLOCK_KEY) == (NOW + COOLDOWN).isoformat()

    http.calls.clear()
    with pytest.raises(NasdaqBlocked, match="next attempt after"):
        asyncio.run(collector().run(_ctx(markets_settings, store, http, NOW + timedelta(hours=1))))
    assert http.calls == []  # paused: nothing sent


def test_after_the_cooldown_one_request_probes_again(markets_settings: MarketsSettings, store: MarketsStore) -> None:
    store.kv_set(BLOCK_KEY, (NOW - timedelta(minutes=1)).isoformat())
    http = RefusingFetcher()
    with pytest.raises(NasdaqBlocked):
        asyncio.run(NasdaqCorporateCollector().run(_ctx(markets_settings, store, http, NOW)))
    assert len(http.calls) == 1
