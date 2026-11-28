"""v2 foundations: HostGuard cooldowns, corporate merge-on-write, embeddings storage, econ status."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from awareness.markets.calendar.corp_merge import merge_corp_event, upsert_merged
from awareness.markets.calendar.econ_merge import finalize_event
from awareness.markets.config import MarketsSettings
from awareness.markets.http import (
    REFUSALS_BEFORE_COOLDOWN,
    Fetcher,
    FetchError,
    HostCoolingDown,
    cooling_hosts,
    guard_key,
)
from awareness.markets.models import CorpEvent, EconEvent, ProviderRef
from awareness.markets.store import MarketsStore

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def _settings(tmp_path: Path) -> MarketsSettings:
    return MarketsSettings(data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon")


async def _no_sleep(_s: float) -> None:
    return None


def _fetcher(tmp_path: Path, handler) -> tuple[Fetcher, MarketsStore]:  # type: ignore[no-untyped-def]
    store = MarketsStore(tmp_path / "s.sqlite")
    fetcher = Fetcher(
        _settings(tmp_path), store, transport=httpx.MockTransport(handler), sleep=_no_sleep, host_intervals={"x.test": 0.0}
    )
    return fetcher, store


async def test_repeated_refusals_cool_the_host_down(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(403, text="denied")

    fetcher, store = _fetcher(tmp_path, handler)
    for _ in range(REFUSALS_BEFORE_COOLDOWN):
        with pytest.raises(FetchError):
            await fetcher.get("https://x.test/a")
    sent = len(calls)
    with pytest.raises(HostCoolingDown):
        await fetcher.get("https://x.test/b")
    assert len(calls) == sent  # nothing sent while cooling down
    assert "x.test" in cooling_hosts(store)
    await fetcher.aclose()


async def test_success_resets_refusal_count_and_scopes_are_separate(tmp_path: Path) -> None:
    state = {"status": 403}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(state["status"], text="x")

    fetcher, store = _fetcher(tmp_path, handler)
    for _ in range(REFUSALS_BEFORE_COOLDOWN - 1):
        with pytest.raises(FetchError):
            await fetcher.get("https://x.test/a")
    state["status"] = 200
    await fetcher.get("https://x.test/a")
    state["status"] = 403
    for _ in range(REFUSALS_BEFORE_COOLDOWN - 1):
        with pytest.raises(FetchError):
            await fetcher.get("https://x.test/a")
    assert store.kv_get(guard_key("x.test")) is None
    # article-scope refusals cool only the article scope
    for _ in range(REFUSALS_BEFORE_COOLDOWN):
        with pytest.raises(FetchError):
            await fetcher.get("https://x.test/story", guard_scope="article")
    with pytest.raises(HostCoolingDown):
        await fetcher.get("https://x.test/story2", guard_scope="article")
    state["status"] = 200
    res = await fetcher.get("https://x.test/feed.xml")  # feed scope unaffected
    assert res.status == 200
    await fetcher.aclose()


async def test_rate_limit_after_budget_cools_host(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"retry-after": "120"}, text="slow down")

    fetcher, store = _fetcher(tmp_path, handler)
    with pytest.raises(FetchError):
        await fetcher.get("https://x.test/a", max_retries=1)
    with pytest.raises(HostCoolingDown):
        await fetcher.get("https://x.test/a")
    until = datetime.fromisoformat(cooling_hosts(store)["x.test"]["until"])
    assert until - datetime.now(UTC) <= timedelta(seconds=130)
    await fetcher.aclose()


def _corp(provider: str, *, status: str = "scheduled", tod: str | None = "unknown", **fields: object) -> CorpEvent:
    return CorpEvent(
        id="e1",
        type="earnings",
        symbol="NTAP",
        company="NetApp",
        date=date(2026, 12, 2),
        time_of_day=tod,  # type: ignore[arg-type]
        status=status,  # type: ignore[arg-type]
        fields=dict(fields),
        sources=[ProviderRef(provider=provider, url=f"https://{provider}.test", fetched_at=NOW)],
    )


def test_corp_merge_ranks_fields_status_and_sources() -> None:
    zacks = _corp("zacks", tod="amc", eps_estimate=2.14, market_cap_musd=32409)
    merged = merge_corp_event(None, zacks)
    assert merged.fields["field_sources"] == {"eps_estimate": "zacks", "market_cap_musd": "zacks"}
    yahoo = _corp("yahoo", status="confirmed", tod="unknown", eps_estimate=2.10, revenue_estimate=1.7e9)
    merged = merge_corp_event(merged, yahoo)
    assert merged.status == "confirmed"
    assert merged.time_of_day == "amc"  # unknown never replaces a known time
    assert merged.fields["eps_estimate"] == 2.10  # same rank: newer value wins
    sec = _corp("sec", status="reported", eps_actual=2.20)
    merged = merge_corp_event(merged, sec)
    assert merged.status == "reported"
    assert {s.provider for s in merged.sources} == {"zacks", "yahoo", "sec"}
    later_zacks = _corp("zacks", eps_actual=2.19)
    merged = merge_corp_event(merged, later_zacks)
    assert merged.fields["eps_actual"] == 2.20  # SEC outranks Zacks
    assert merged.fields["date_sources"] == {"zacks": "2026-12-02", "yahoo": "2026-12-02", "sec": "2026-12-02"}


def test_upsert_merged_persists_one_row(tmp_path: Path) -> None:
    store = MarketsStore(tmp_path / "s.sqlite")
    upsert_merged(store, [_corp("zacks", eps_estimate=1.0)])
    upsert_merged(store, [_corp("yahoo", status="confirmed", revenue_estimate=5.0)])
    row = store.get_corp("e1")
    assert row is not None
    assert row.status == "confirmed"
    assert row.fields["eps_estimate"] == 1.0 and row.fields["revenue_estimate"] == 5.0


def test_embeddings_round_trip_and_prune(tmp_path: Path) -> None:
    store = MarketsStore(tmp_path / "s.sqlite")
    store.put_embeddings("m1", {"a": [0.5, -0.25], "b": [1.0, 0.0]})
    got = store.get_embeddings("m1", ["a", "b", "c"])
    assert set(got) == {"a", "b"} and got["a"] == [0.5, -0.25]
    assert store.get_embeddings("other-model", ["a"]) == {}


def test_actual_unavailable_survives_finalize_until_an_actual_arrives() -> None:
    ev = EconEvent(
        id="x", country="US", title="CPI m/m", scheduled_at=NOW, status="actual_unavailable",
        sources=[ProviderRef(provider="mql5", fetched_at=NOW)],
    )
    assert finalize_event(ev, now=NOW).status == "actual_unavailable"
    released = finalize_event(ev.model_copy(update={"actual": "0.3%", "actual_value": 0.3}), now=NOW)
    assert released.status == "released"
