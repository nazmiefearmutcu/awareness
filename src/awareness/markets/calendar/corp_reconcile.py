"""Corporate-calendar reconciliation (spec v2 §6).

* **Collapse**: the same company's earnings reported by several providers on dates up to
  ``COLLAPSE_DAYS`` apart are one event. The most authoritative date wins (SEC reported > Yahoo
  confirmed > Nasdaq > Zacks > optional-key providers > Yahoo estimated); the others are merged into it
  (fields, sources, ``date_sources``) and deleted. Disagreeing dates set ``fields.date_conflict``.
* **Past events**: an earnings event dated more than ``REPORT_GRACE_DAYS`` ago that is still
  scheduled/confirmed/estimated becomes ``reported`` when an EPS actual is known, else ``unconfirmed``.
* **Stale sources**: an upcoming event whose every source was fetched more than ``STALE_SOURCE_DAYS`` ago is
  flagged ``fields.stale = True`` (e.g. Nasdaq rows frozen since the refusal began) so a consumer can say so.

No network; idempotent.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime, timedelta

from awareness.markets.calendar.corp_merge import merge_corp_event
from awareness.markets.collectors.base import CollectorContext, CollectorResult
from awareness.markets.models import CorpEvent, ensure_utc

COLLAPSE_DAYS = 3
REPORT_GRACE_DAYS = 2
STALE_SOURCE_DAYS = 7
_PENDING = {"scheduled", "confirmed", "estimated"}


def date_authority(event: CorpEvent) -> int:
    """Lower = more authoritative date."""
    providers = {s.provider for s in event.sources}
    ranks = [5]
    if ("sec" in providers and event.status == "reported") or "kap" in providers:
        ranks.append(0)
    if "yahoo" in providers and event.status == "confirmed":
        ranks.append(1)
    if "nasdaq" in providers:
        ranks.append(2)
    if "zacks" in providers:
        ranks.append(3)
    if providers & {"alphavantage", "finnhub"}:
        ranks.append(4)
    return min(ranks)


def _collapse_group(group: list[CorpEvent]) -> tuple[CorpEvent, list[str]]:
    """Merge one cluster into its most authoritative member; returns (kept, deleted ids)."""
    ordered = sorted(group, key=lambda e: (date_authority(e), e.date, e.id))
    kept = ordered[0]
    removed: list[str] = []
    for other in ordered[1:]:
        kept = merge_corp_event(kept, other.model_copy(update={"id": kept.id, "date": other.date}))
        kept = kept.model_copy(update={"date": ordered[0].date})
        removed.append(other.id)
    date_sources: dict[str, str] = {}
    for member in group:  # every provider's own date, including members stored before date_sources existed
        date_sources.update(dict(member.fields.get("date_sources") or {}))
        for src in member.sources:
            date_sources.setdefault(src.provider, member.date.isoformat())
    fields = dict(kept.fields)
    fields["date_sources"] = date_sources
    fields["date_conflict"] = len(set(date_sources.values())) > 1
    return kept.model_copy(update={"fields": fields}), removed


def collapse_earnings(events: Iterable[CorpEvent]) -> tuple[list[CorpEvent], list[str]]:
    """Cluster each symbol's earnings dated within ``COLLAPSE_DAYS`` of each other (two SEC-reported
    events stay separate). Returns (changed kept events, ids to delete)."""
    by_symbol: dict[str, list[CorpEvent]] = defaultdict(list)
    for event in events:
        if event.type == "earnings" and event.symbol:
            by_symbol[event.symbol].append(event)
    changed: list[CorpEvent] = []
    deleted: list[str] = []
    for items in by_symbol.values():
        items.sort(key=lambda e: e.date)
        cluster: list[CorpEvent] = []
        for event in [*items, None]:
            if event is not None and cluster and (event.date - cluster[-1].date).days <= COLLAPSE_DAYS:
                both_sec = date_authority(event) == 0 and any(date_authority(c) == 0 for c in cluster)
                if not both_sec:
                    cluster.append(event)
                    continue
            if len(cluster) > 1:
                kept, removed = _collapse_group(cluster)
                changed.append(kept)
                deleted.extend(removed)
            cluster = [event] if event is not None else []
    return changed, deleted


def settle_past(events: Iterable[CorpEvent], *, today: date) -> list[CorpEvent]:
    out: list[CorpEvent] = []
    for event in events:
        if event.type != "earnings" or event.status not in _PENDING:
            continue
        if event.date > today - timedelta(days=REPORT_GRACE_DAYS):
            continue
        status = "reported" if event.fields.get("eps_actual") is not None else "unconfirmed"
        out.append(event.model_copy(update={"status": status}))
    return out


def flag_stale(events: Iterable[CorpEvent], *, now: datetime, today: date) -> list[CorpEvent]:
    out: list[CorpEvent] = []
    cutoff = ensure_utc(now) - timedelta(days=STALE_SOURCE_DAYS)  # type: ignore[operator]
    for event in events:
        if event.date < today or not event.sources:
            continue
        stale = all(s.fetched_at < cutoff for s in event.sources)
        if bool(event.fields.get("stale")) != stale:
            fields = dict(event.fields)
            fields["stale"] = stale
            out.append(event.model_copy(update={"fields": fields}))
    return out


class CorpReconcileCollector:
    name = "corp.reconcile"
    interval_s = 3600
    lock_group: str | None = "corp"

    async def run(self, ctx: CollectorContext) -> CollectorResult:
        now = ensure_utc(ctx.now())
        assert now is not None
        today = now.date()
        window = ctx.store.query_corp(today - timedelta(days=45), today + timedelta(days=90), limit=200_000)
        collapsed, deleted = collapse_earnings(window)
        if collapsed:
            ctx.store.upsert_corp_events(collapsed)
        if deleted:
            ctx.store.delete_corp_events(deleted)
        refreshed = ctx.store.query_corp(today - timedelta(days=45), today + timedelta(days=90), limit=200_000)
        settled = settle_past(refreshed, today=today)
        by_id = {e.id: e for e in settled}
        stale = flag_stale([by_id.get(e.id, e) for e in refreshed], now=now, today=today)
        for event in stale:
            by_id[event.id] = event
        stamped = [e.model_copy(update={"updated_at": now}) for e in by_id.values()]
        if stamped:
            ctx.store.upsert_corp_events(stamped)
        notes = [f"collapsed={len(deleted)}", f"settled={len(settled)}", f"stale_flags={len(stale)}"]
        return CollectorResult(items=len(collapsed) + len(stamped), notes=notes)


__all__ = ["CorpReconcileCollector", "collapse_earnings", "date_authority", "flag_stale", "settle_past"]
