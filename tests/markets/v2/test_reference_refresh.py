"""A new SEC ticker list reaches the running service: entity linker reload and IPO listed-issuer flags (no network)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any

import pytest

from awareness.markets.calendar import sec_ipo
from awareness.markets.calendar.sec_ipo import (
    REF_STAMP_KEY,
    IndexRow,
    SecIpoCollector,
    advance,
    deal_event,
    load_deals,
    persist_deal,
    refresh_listed_flags,
)
from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import FetchError, FetchResult
from awareness.markets.news.pipeline import NewsPipeline
from awareness.markets.ref.sec_tickers import SEC_TICKERS_URL, SecIssuer, SecTickersCollector
from awareness.markets.sources.registry import PublisherRegistry
from awareness.markets.store import MarketsStore

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
T0 = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)  # the SEC fetch time of the stored deal row
CIK = 2013320
TICKER = "ZZTEST"
EMPTY_INDEX = (
    "Description:           Daily Index of EDGAR Dissemination Feed by Form Type\n"
    "Form Type   Company Name                                                  CIK\n"
    "---------------------------------------------------------------------------------------------\n"
)


# ── fakes ────────────────────────────────────────────────────────────────────


class FakeLinker:
    def link(self, title: str, text: str | None = None, *, language: str | None = None) -> list[Any]:
        return []


class FakeGate:
    def evaluate(self, item: Any, publisher: Any, *, now: Any, finance_relevance: float, **kwargs: Any) -> Any:
        raise AssertionError("not called in these tests")


class FakeIndexHttp:
    """Every daily index is published and empty: the walk is harmless."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def get(self, url: str, **kwargs: object) -> FetchResult:
        self.calls.append(url)
        return FetchResult(url=url, status=200, content=EMPTY_INDEX.encode(), headers={}, fetched_at=NOW)


class DownIndexHttp:
    """Every daily index request fails with a 503 (SEC unreachable)."""

    async def get(self, url: str, **kwargs: object) -> FetchResult:
        raise FetchError(url, 503, "down")


class FakeSecTickersHttp:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.body = json.dumps(payload).encode()
        self.urls: list[str] = []

    async def get(self, url: str, **kwargs: object) -> FetchResult:
        self.urls.append(url)
        return FetchResult(url=url, status=200, content=self.body, headers={}, fetched_at=NOW)


class ReloadCounter:
    def __init__(self) -> None:
        self.calls = 0

    def reload_reference(self) -> bool:
        self.calls += 1
        return True


class ReloadRaises:
    def reload_reference(self) -> bool:
        raise RuntimeError("ticker file unreadable")


class ReloadNoFactory:
    def reload_reference(self) -> bool:
        return False


def _payload(count: int = 1100) -> dict[str, Any]:
    """Synthetic issuers in the SEC company_tickers.json shape (test scaffolding, not provider data)."""
    return {str(i): {"cik_str": 100000 + i, "ticker": f"TK{i}", "title": f"Issuer {i} Inc."} for i in range(count)}


def _ticker_file(settings: MarketsSettings) -> None:
    """A ticker reference that lists the test CIK (test scaffolding, not provider data)."""
    settings.ref_dir.mkdir(parents=True, exist_ok=True)
    payload = {"0": {"cik_str": CIK, "ticker": TICKER, "title": "Test Issuer One"}}
    (settings.ref_dir / "company_tickers.json").write_text(json.dumps(payload), encoding="utf-8")


def _ctx(settings: MarketsSettings, store: MarketsStore, http: Any, pipeline: Any = None) -> CollectorContext:
    return CollectorContext(
        settings=settings, store=store, http=http, registry=None, pipeline=pipeline,  # type: ignore[arg-type]
        now=lambda: NOW,  # type: ignore[arg-type]
    )


def _pipeline(store: MarketsStore, settings: MarketsSettings, linker: Any, linker_factory: Any = None) -> NewsPipeline:
    return NewsPipeline(
        settings=settings, store=store, registry=PublisherRegistry([]), fetcher=None, linker=linker,
        taxonomy=object(), scorer=object(), gate=FakeGate(), clusterer=object(),  # type: ignore[arg-type]
        importance=lambda *a, **k: 30.0, now=lambda: NOW, linker_factory=linker_factory,
    )


def _deal_row() -> IndexRow:
    return IndexRow(
        form="S-1", company="Test Issuer One Inc", cik=CIK, filed=date(2026, 11, 2),
        file_name="edgar/data/2013320/0000000000-26-000001.txt",
    )


def _stored_deal(store: MarketsStore) -> Any:
    """A filed-stage deal written while the ticker list did not list its issuer (listed False, no symbol)."""
    deals: dict[int, Any] = {}
    deal = advance(deals, _deal_row())
    assert deal is not None
    persist_deal(store, deal, issuer=None, fetched_at=T0)
    return deal


# ── 1. pipeline: reload_reference ────────────────────────────────────────────


def test_reload_reference_swaps_linker_when_factory_given(markets_settings, store) -> None:
    old, new = FakeLinker(), FakeLinker()
    pipeline = _pipeline(store, markets_settings, old, linker_factory=lambda: new)
    assert pipeline.reload_reference() is True
    assert pipeline.linker is new


def test_reload_reference_without_factory_keeps_linker(markets_settings, store) -> None:
    old = FakeLinker()
    pipeline = _pipeline(store, markets_settings, old)
    assert pipeline.reload_reference() is False
    assert pipeline.linker is old


def test_reload_reference_factory_error_propagates_and_keeps_old_linker(markets_settings, store) -> None:
    old = FakeLinker()

    def broken() -> Any:
        raise OSError("ref file corrupt")

    pipeline = _pipeline(store, markets_settings, old, linker_factory=broken)
    with pytest.raises(OSError, match="ref file corrupt"):
        pipeline.reload_reference()
    assert pipeline.linker is old


# ── 2. SecTickersCollector: reload after the file is written ─────────────────


async def test_sec_tickers_reloads_pipeline_and_notes_issuer_count(markets_settings, store) -> None:
    http = FakeSecTickersHttp(_payload())
    pipeline = ReloadCounter()
    result = await SecTickersCollector().run(_ctx(markets_settings, store, http, pipeline))
    assert http.urls == [SEC_TICKERS_URL]
    assert (markets_settings.ref_dir / "company_tickers.json").exists()
    assert pipeline.calls == 1
    assert result.items == 1100
    assert result.notes == ["entity linker reloaded with 1100 SEC issuers"]


async def test_sec_tickers_reload_failure_still_succeeds_with_note(markets_settings, store) -> None:
    http = FakeSecTickersHttp(_payload())
    result = await SecTickersCollector().run(_ctx(markets_settings, store, http, ReloadRaises()))
    assert (markets_settings.ref_dir / "company_tickers.json").exists()
    assert result.items == 1100
    assert result.notes == ["entity linker reload failed: RuntimeError: ticker file unreadable"]


async def test_sec_tickers_without_pipeline_has_no_reload_note(markets_settings, store) -> None:
    http = FakeSecTickersHttp(_payload())
    result = await SecTickersCollector().run(_ctx(markets_settings, store, http, None))
    assert result.items == 1100
    assert result.notes == []


# ── 3. IPO listed-issuer refresh ─────────────────────────────────────────────


def test_refresh_listed_flags_sets_flag_symbol_and_keeps_sec_fetch_time(markets_settings, store) -> None:
    deal = _stored_deal(store)
    deals = load_deals(store)
    issuers = {CIK: SecIssuer(cik=CIK, ticker=TICKER, title="Test Issuer One", rank=0)}

    assert refresh_listed_flags(store, deals, issuers) == 1

    stored = store.get_corp(deal.event_id)
    assert stored is not None
    assert stored.fields["listed_issuer"] is True
    assert stored.symbol == TICKER
    sec_sources = [s for s in stored.sources if s.provider == "sec"]
    assert len(sec_sources) == 1 and sec_sources[0].fetched_at == T0
    assert stored.updated_at == T0

    assert refresh_listed_flags(store, deals, issuers) == 0


def test_refresh_listed_flags_delisted_issuer_is_not_rewritten_every_call(markets_settings, store) -> None:
    deal = _stored_deal(store)
    deals = load_deals(store)
    listed = {CIK: SecIssuer(cik=CIK, ticker=TICKER, title="Test Issuer One", rank=0)}
    assert refresh_listed_flags(store, deals, listed) == 1

    # Delisted: the flag flips to False, while the merge keeps the stored symbol (it is never cleared).
    assert refresh_listed_flags(store, deals, {}) == 1
    stored = store.get_corp(deal.event_id)
    assert stored is not None
    assert stored.fields["listed_issuer"] is False
    assert stored.symbol == TICKER
    assert refresh_listed_flags(store, deals, {}) == 0


def test_refresh_listed_flags_skips_deals_without_stored_event(markets_settings, store) -> None:
    deals = {CIK: advance({}, _deal_row())}
    issuers = {CIK: SecIssuer(cik=CIK, ticker=TICKER, title="Test Issuer One", rank=0)}
    assert refresh_listed_flags(store, deals, issuers) == 0


async def test_collector_refreshes_flags_once_per_ticker_stamp(markets_settings, store, monkeypatch) -> None:
    _ticker_file(markets_settings)
    deal = _stored_deal(store)
    calls: list[int] = []
    real = sec_ipo.refresh_listed_flags

    def counting(*args: Any, **kwargs: Any) -> int:
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(sec_ipo, "refresh_listed_flags", counting)
    store.kv_set("ref.sec_tickers.fetched_at", "2026-11-28T00:00:00+00:00")

    collector = SecIpoCollector(backfill_days=2, max_days_per_run=3)
    result = await collector.run(_ctx(markets_settings, store, FakeIndexHttp()))
    assert len(calls) == 1
    assert store.kv_get(REF_STAMP_KEY) == "2026-11-28T00:00:00+00:00"
    assert any("listed-issuer flags refreshed on 1 deals (new SEC ticker list)" == n for n in result.notes)
    stored = store.get_corp(deal.event_id)
    assert stored is not None and stored.symbol == TICKER

    await collector.run(_ctx(markets_settings, store, FakeIndexHttp()))
    assert len(calls) == 1  # same stamp: the pass does not run again


async def test_collector_skips_refresh_when_stamp_already_applied(markets_settings, store, monkeypatch) -> None:
    _ticker_file(markets_settings)
    _stored_deal(store)
    stamp = "2026-11-28T00:00:00+00:00"
    store.kv_set("ref.sec_tickers.fetched_at", stamp)
    store.kv_set(REF_STAMP_KEY, stamp)
    calls: list[int] = []

    def counting(*args: Any, **kwargs: Any) -> int:
        calls.append(1)
        return 0

    monkeypatch.setattr(sec_ipo, "refresh_listed_flags", counting)
    await SecIpoCollector(backfill_days=2, max_days_per_run=3).run(_ctx(markets_settings, store, FakeIndexHttp()))
    assert calls == []


async def test_collector_without_ticker_file_does_not_stamp(markets_settings, store) -> None:
    _stored_deal(store)
    store.kv_set("ref.sec_tickers.fetched_at", "2026-11-28T00:00:00+00:00")
    await SecIpoCollector(backfill_days=2, max_days_per_run=3).run(_ctx(markets_settings, store, FakeIndexHttp()))
    assert store.kv_get(REF_STAMP_KEY) is None  # no list yet: the refresh must run once the list exists


def test_stamp_fallback_uses_stage_date_midnight_when_no_sec_source(markets_settings, store) -> None:
    deal = _stored_deal(store)
    stored = store.get_corp(deal.event_id)
    assert stored is not None
    stripped = stored.model_copy(update={"sources": [], "updated_at": None})
    assert sec_ipo._sec_fetched_at(stripped, deal.stage_date) == datetime(2026, 11, 2, tzinfo=UTC)
    assert sec_ipo._sec_fetched_at(stored, deal.stage_date) == T0  # the stored SEC source wins over the fallbacks


def test_real_build_wires_linker_factory_and_reload_swaps_linker(markets_settings, store, monkeypatch) -> None:
    from awareness.markets.nlp import entities

    built: list[object] = []

    def fresh_linker(settings: Any) -> object:
        sentinel = object()
        built.append(sentinel)
        return sentinel

    monkeypatch.setattr(entities.EntityLinker, "from_settings", staticmethod(fresh_linker))
    settings = MarketsSettings(
        data_dir=markets_settings.data_dir, autostart_runner=False, sentiment_backend="lexicon", ml_enabled=False,
    )
    pipeline = NewsPipeline.build(settings=settings, store=store, registry=PublisherRegistry([]), fetcher=None)
    initial = pipeline.linker
    assert len(built) == 1 and pipeline.linker is built[0]

    assert pipeline.reload_reference() is True
    assert len(built) == 2
    assert pipeline.linker is built[1] and pipeline.linker is not initial


async def test_sec_tickers_reload_false_adds_no_reloaded_note(markets_settings, store) -> None:
    http = FakeSecTickersHttp(_payload())
    result = await SecTickersCollector().run(_ctx(markets_settings, store, http, ReloadNoFactory()))
    assert result.items == 1100
    assert not any("reloaded" in note for note in result.notes)


def test_refresh_prefers_sec_source_fetch_time_over_updated_at(markets_settings, store) -> None:
    deal = _stored_deal(store)
    stored = store.get_corp(deal.event_id)
    assert stored is not None
    later = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
    store.upsert_corp_events([stored.model_copy(update={"updated_at": later})])

    assert refresh_listed_flags(store, load_deals(store), {CIK: SecIssuer(cik=CIK, ticker=TICKER, title="T", rank=0)}) == 1
    refreshed = store.get_corp(deal.event_id)
    assert refreshed is not None
    sec_sources = [s for s in refreshed.sources if s.provider == "sec"]
    assert len(sec_sources) == 1 and sec_sources[0].fetched_at == T0


async def test_refresh_runs_and_is_stamped_even_when_index_walk_fails(markets_settings, store) -> None:
    _ticker_file(markets_settings)
    deal = _stored_deal(store)
    stamp = "2026-11-28T00:00:00+00:00"
    store.kv_set("ref.sec_tickers.fetched_at", stamp)

    with pytest.raises(FetchError):
        await SecIpoCollector(backfill_days=2, max_days_per_run=3).run(_ctx(markets_settings, store, DownIndexHttp()))

    stored = store.get_corp(deal.event_id)
    assert stored is not None and stored.fields["listed_issuer"] is True and stored.symbol == TICKER
    assert store.kv_get(REF_STAMP_KEY) == stamp


async def test_failed_refresh_does_not_block_walk_and_is_retried(markets_settings, store, monkeypatch) -> None:
    _ticker_file(markets_settings)
    _stored_deal(store)
    stamp = "2026-11-28T00:00:00+00:00"
    store.kv_set("ref.sec_tickers.fetched_at", stamp)
    http = FakeIndexHttp()

    def broken(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("db locked")

    monkeypatch.setattr(sec_ipo, "refresh_listed_flags", broken)
    result = await SecIpoCollector(backfill_days=2, max_days_per_run=3).run(_ctx(markets_settings, store, http))

    assert http.calls  # the index walk still ran
    assert any(
        "listed-issuer refresh failed, retried next run: RuntimeError: db locked" in note for note in result.notes
    )
    assert store.kv_get(REF_STAMP_KEY) is None


async def test_listed_row_without_symbol_gets_symbol_once(markets_settings, store) -> None:
    deal = advance({}, _deal_row())
    assert deal is not None
    persist_deal(store, deal, issuer=None, fetched_at=T0)
    # A row listed_issuer=True but symbol=None (the state the rewrite condition's symbol clause repairs).
    store.upsert_corp_events([deal_event(deal, symbol=None, listed=True, fetched_at=T0)])
    stored = store.get_corp(deal.event_id)
    assert stored is not None and stored.symbol is None and stored.fields["listed_issuer"] is True

    issuers = {CIK: SecIssuer(cik=CIK, ticker=TICKER, title="Test Issuer One", rank=0)}
    assert refresh_listed_flags(store, load_deals(store), issuers) == 1
    repaired = store.get_corp(deal.event_id)
    assert repaired is not None and repaired.symbol == TICKER
    assert refresh_listed_flags(store, load_deals(store), issuers) == 0
