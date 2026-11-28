"""v2 reconciliation: economic past-release honesty, corporate collapse/settle/stale flags."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from awareness.markets.calendar.corp_reconcile import (
    CorpReconcileCollector,
    collapse_earnings,
    flag_stale,
    settle_past,
)
from awareness.markets.calendar.econ_merge import MergeState
from awareness.markets.calendar.econ_reconcile import (
    EconReconcileCollector,
    core_tokens,
    reconcile_events,
    superseded_stale_rows,
    surprise_stdevs,
)
from awareness.markets.calendar.economic import STATE_KEY
from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.models import CorpEvent, EconEvent, ProviderRef
from awareness.markets.store import MarketsStore

NOW = datetime(2026, 11, 29, 12, tzinfo=UTC)
TODAY = NOW.date()


def _econ(eid: str, *, hours_ago: float, forecast: str | None = "0.3%", actual: str | None = None,
          title: str = "CPI m/m", surprise: float | None = None, status: str = "scheduled") -> EconEvent:
    return EconEvent(
        id=eid, country="US", title=title, scheduled_at=NOW - timedelta(hours=hours_ago), forecast=forecast,
        forecast_value=0.3 if forecast else None, actual=actual, actual_value=0.4 if actual else None,
        surprise=surprise, status=status,  # type: ignore[arg-type]
        sources=[ProviderRef(provider="mql5", fetched_at=NOW)],
    )


def test_value_bearing_past_events_become_actual_unavailable() -> None:
    state = MergeState(value_provider={"a": {"forecast": "mql5"}})
    events = [
        _econ("a", hours_ago=72),                                   # numeric, 3 days old, no actual
        _econ("b", hours_ago=10),                                   # inside the grace period
        _econ("c", hours_ago=72, forecast=None, title="Fed Chair Powell Speaks"),  # value-less
        _econ("d", hours_ago=72, actual="0.4%", status="released"),
    ]
    changed = {e.id: e for e in reconcile_events(events, now=NOW, state=state, stdevs={})}
    assert changed["a"].status == "actual_unavailable"
    assert changed["a"].consensus_source == "mql5"
    assert "b" not in changed and "c" not in changed
    assert "d" not in changed or changed["d"].status == "released"


def test_surprise_z_from_history() -> None:
    history = [_econ(f"h{i}", hours_ago=24 * 30 * (i + 1), actual="x", status="released", surprise=s)
               for i, s in enumerate([0.1, -0.1, 0.2, -0.2, 0.1, -0.1])]
    stdevs = surprise_stdevs(history)
    target = _econ("t", hours_ago=1, actual="0.6%", status="released", surprise=0.3)
    (changed,) = reconcile_events([target], now=NOW, state=MergeState(), stdevs=stdevs)
    assert changed.surprise_z is not None and changed.surprise_z > 1.5


async def test_econ_reconcile_collector_is_idempotent(tmp_path: Path) -> None:
    store = MarketsStore(tmp_path / "s.sqlite")
    store.upsert_econ_events([_econ("a", hours_ago=72)])
    store.kv_set(STATE_KEY, {"aliases": {}, "value_provider": {"a": {"forecast": "mql5"}}})
    ctx = CollectorContext(settings=MarketsSettings(data_dir=tmp_path), store=store, http=None, registry=None,  # type: ignore[arg-type]
                           now=lambda: NOW)
    first = await EconReconcileCollector().run(ctx)
    second = await EconReconcileCollector().run(ctx)
    assert first.items == 1 and second.items == 0
    (stored,) = store.query_econ(NOW - timedelta(days=5), NOW)
    assert stored.status == "actual_unavailable"


def _corp(eid: str, provider: str, day: date, *, status: str = "scheduled", fetched: datetime = NOW, **fields: object) -> CorpEvent:
    return CorpEvent(
        id=eid, type="earnings", symbol="NTAP", company="NetApp", date=day, status=status,  # type: ignore[arg-type]
        fields=dict(fields), sources=[ProviderRef(provider=provider, fetched_at=fetched)],
    )


def test_collapse_keeps_most_authoritative_date_and_flags_conflict() -> None:
    zacks = _corp("z", "zacks", TODAY + timedelta(days=3), eps_estimate=2.1)
    yahoo = _corp("y", "yahoo", TODAY + timedelta(days=4), status="confirmed", revenue_estimate=1.7e9)
    other = _corp("o", "zacks", TODAY + timedelta(days=60))
    changed, deleted = collapse_earnings([zacks, yahoo, other])
    assert deleted == ["z"]
    (kept,) = changed
    assert kept.id == "y" and kept.date == TODAY + timedelta(days=4)
    assert kept.fields["eps_estimate"] == 2.1 and kept.fields["date_conflict"] is True


def test_settle_and_stale_flags() -> None:
    past = _corp("p", "zacks", TODAY - timedelta(days=5))
    past_reported = _corp("q", "zacks", TODAY - timedelta(days=5), eps_actual=1.0)
    settled = {e.id: e.status for e in settle_past([past, past_reported], today=TODAY)}
    assert settled == {"p": "unconfirmed", "q": "reported"}
    old = _corp("s", "nasdaq", TODAY + timedelta(days=2), fetched=NOW - timedelta(days=20))
    (flagged,) = flag_stale([old], now=NOW, today=TODAY)
    assert flagged.fields["stale"] is True


async def test_corp_reconcile_collector(tmp_path: Path) -> None:
    store = MarketsStore(tmp_path / "s.sqlite")
    store.upsert_corp_events([
        _corp("z", "zacks", TODAY + timedelta(days=3)),
        _corp("y", "yahoo", TODAY + timedelta(days=4), status="confirmed"),
        _corp("p", "zacks", TODAY - timedelta(days=5)),
    ])
    ctx = CollectorContext(settings=MarketsSettings(data_dir=tmp_path), store=store, http=None, registry=None,  # type: ignore[arg-type]
                           now=lambda: NOW)
    await CorpReconcileCollector().run(ctx)
    rows = {e.id: e for e in store.query_corp(TODAY - timedelta(days=30), TODAY + timedelta(days=30))}
    assert set(rows) == {"y", "p"}
    assert rows["p"].status == "unconfirmed"


def test_stale_nasdaq_copies_superseded_by_live_rows() -> None:
    at = NOW + timedelta(days=1)
    def ev(eid: str, title: str, provider: str, minutes: int = 0) -> EconEvent:
        return EconEvent(id=eid, country="DE", title=title, scheduled_at=at + timedelta(minutes=minutes),
                         sources=[ProviderRef(provider=provider, fetched_at=NOW)])
    rows = [
        ev("n1", "German Retail Sales (1 of 2)", "nasdaq"),
        ev("n2", "German Unemployment Change", "nasdaq"),
        ev("m1", "Retail Sales m/m", "mql5"),
        ev("n3", "German Retail Sales (2 of 2)", "nasdaq", minutes=600),  # outside the window: kept
    ]
    assert core_tokens("German Retail Sales (1 of 2)") == {"retail", "sales"}
    assert superseded_stale_rows(rows) == ["n1"]
