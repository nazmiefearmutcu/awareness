"""Economic-calendar reconciliation (spec v2 §5).

Runs after the value providers (MQL5, ForexFactory, official actuals) and keeps stored events honest:

* A value-bearing event (it had a forecast or a previous) whose release time is more than
  ``ACTUAL_GRACE`` in the past and that still has no actual becomes ``actual_unavailable`` — never
  silently ``scheduled``. An actual arriving later turns it into ``released`` (merge/finalize rule).
  Value-less events (speeches, meetings without numbers) are left alone; the API marks them ``is_past``.
* ``consensus_source``: the provider that supplied the forecast (from the merge state).
* ``surprise_z``: surprise divided by the standard deviation of that series' past surprises, when at least
  ``MIN_SURPRISE_HISTORY`` released events of the same country + normalised title are stored.

No network. Re-running with no change writes nothing.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta

from awareness.markets.calendar.econ_common import normalize_title, utc_of
from awareness.markets.calendar.econ_merge import MergeState
from awareness.markets.calendar.economic import STATE_KEY
from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.models import EconEvent

ACTUAL_GRACE = timedelta(hours=48)
LOOKBACK = timedelta(days=21)
HISTORY = timedelta(days=3 * 365)
MIN_SURPRISE_HISTORY = 6


def has_values(event: EconEvent) -> bool:
    """True when the event is a numeric release (a forecast or a previous value was published)."""
    return any(
        v is not None for v in (event.forecast, event.forecast_value, event.previous, event.previous_value)
    )


def series_key(event: EconEvent) -> tuple[str, str]:
    return event.country.upper(), normalize_title(event.title)


def surprise_stdevs(history: Iterable[EconEvent]) -> dict[tuple[str, str], tuple[float, int]]:
    """Population standard deviation of past surprises per series: ``{key: (stdev, n)}``."""
    buckets: dict[tuple[str, str], list[float]] = defaultdict(list)
    for event in history:
        if event.surprise is not None and math.isfinite(event.surprise):
            buckets[series_key(event)].append(float(event.surprise))
    out: dict[tuple[str, str], tuple[float, int]] = {}
    for key, values in buckets.items():
        if len(values) < MIN_SURPRISE_HISTORY:
            continue
        mean = sum(values) / len(values)
        var = sum((v - mean) ** 2 for v in values) / len(values)
        if var > 1e-18:
            out[key] = (math.sqrt(var), len(values))
    return out


def reconcile_events(
    events: Iterable[EconEvent],
    *,
    now: datetime,
    state: MergeState,
    stdevs: Mapping[tuple[str, str], tuple[float, int]],
) -> list[EconEvent]:
    """Return the events whose status / consensus_source / surprise_z changed (pure)."""
    stamp = utc_of(now)
    changed: list[EconEvent] = []
    for event in events:
        update: dict[str, object] = {}
        no_actual = event.actual is None and event.actual_value is None
        if (
            event.status == "scheduled"
            and no_actual
            and has_values(event)
            and event.scheduled_at <= stamp - ACTUAL_GRACE
        ):
            update["status"] = "actual_unavailable"
        supplier = (state.value_provider.get(event.id) or {}).get("forecast")
        if event.forecast is not None or event.forecast_value is not None:
            if supplier and event.consensus_source != supplier:
                update["consensus_source"] = supplier
        elif event.consensus_source is not None:
            update["consensus_source"] = None
        z: float | None = None
        if event.surprise is not None:
            stdev = stdevs.get(series_key(event))
            if stdev is not None:
                z = round(event.surprise / stdev[0], 2)
        if z != event.surprise_z:
            update["surprise_z"] = z
        if update:
            changed.append(event.model_copy(update={**update, "updated_at": stamp}))
    return changed


STALE_ONLY_PROVIDERS = frozenset({"nasdaq"})  # paused source: its rows froze when it began refusing this client
LIVE_PROVIDERS = frozenset({"mql5", "forexfactory", "bea", "census", "fredcal", "fed", "ecb", "boe", "boj", "tcmb"})
SUPERSEDE_WINDOW = timedelta(minutes=90)
_PART_RE = re.compile(r"\(\s*\d+\s+of\s+\d+\s*\)", re.IGNORECASE)
_COUNTRY_WORDS = frozenset({
    "german", "germany", "french", "france", "spanish", "spain", "italian", "italy", "swiss", "switzerland",
    "japanese", "japan", "chinese", "china", "canadian", "canada", "australian", "australia", "british", "uk",
    "us", "u.s.", "euro", "eurozone", "zone", "area", "brazilian", "brazil", "mexican", "mexico", "korean", "korea",
    "indian", "india", "turkish", "turkey", "norwegian", "norway", "swedish", "sweden", "dutch", "zealand", "new",
    "south", "african", "singapore", "hong", "kong", "nsa", "n.s.a.", "s.a.", "sa", "prelim", "preliminary", "flash",
    "final", "mom", "yoy", "qoq", "m/m", "y/y", "q/q", "(m/m)", "(y/y)", "(q/q)",
})


def core_tokens(title: str) -> set[str]:
    """Title tokens without country adjectives, release-part markers and period suffixes."""
    text = normalize_title(_PART_RE.sub(" ", title))
    return {t for t in re.split(r"[\s,;:()]+", text) if t and t not in _COUNTRY_WORDS and not t.isdigit() and t != "of"}


def superseded_stale_rows(events: Iterable[EconEvent]) -> list[str]:
    """Ids of rows that only a paused provider (Nasdaq) supplied and that a live provider now covers: same country,
    within ``SUPERSEDE_WINDOW`` and sharing at least half of their core title tokens. Those frozen copies otherwise
    show next to the live row (e.g. "German Retail Sales (1 of 2)" beside MQL5's "Retail Sales m/m")."""
    items = list(events)
    live = [e for e in items if {s.provider for s in e.sources} & LIVE_PROVIDERS]
    out: list[str] = []
    for event in items:
        providers = {s.provider for s in event.sources}
        if not providers or not providers <= STALE_ONLY_PROVIDERS:
            continue
        mine = core_tokens(event.title)
        if not mine:
            continue
        for other in live:
            if other.country != event.country or abs(other.scheduled_at - event.scheduled_at) > SUPERSEDE_WINDOW:
                continue
            theirs = core_tokens(other.title)
            if theirs and len(mine & theirs) / min(len(mine), len(theirs)) >= 0.5:
                out.append(event.id)
                break
    return out


class EconReconcileCollector:
    """Keeps past releases honest and annotates consensus provenance and surprise size."""

    name = "econ.reconcile"
    interval_s = 1800
    lock_group: str | None = "econ"

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        now = utc_of(ctx.now())
        recent = ctx.store.query_econ(now - LOOKBACK, now + timedelta(days=14), min_importance=1, limit=50_000)
        stale_dupes = superseded_stale_rows(recent)
        if stale_dupes:
            ctx.store.delete_econ_events(stale_dupes)
            gone = set(stale_dupes)
            recent = [e for e in recent if e.id not in gone]
        history = ctx.store.query_econ(now - HISTORY, now, min_importance=1, statuses=["released", "revised"], limit=200_000)
        state = MergeState.from_json(ctx.store.kv_get(STATE_KEY))
        changed = reconcile_events(recent, now=now, state=state, stdevs=surprise_stdevs(history))
        ctx.store.upsert_econ_events(changed)
        unavailable = sum(1 for e in changed if e.status == "actual_unavailable")
        notes = [f"actual_unavailable={unavailable}"] if unavailable else []
        if stale_dupes:
            notes.append(f"superseded_stale_rows={len(stale_dupes)}")
        return CollectorResult(items=len(changed) + len(stale_dupes), notes=notes)


__all__ = ["ACTUAL_GRACE", "EconReconcileCollector", "has_values", "reconcile_events", "surprise_stdevs"]
