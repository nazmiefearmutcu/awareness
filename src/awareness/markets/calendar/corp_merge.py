"""Merge-on-write for corporate events coming from several providers (v2).

Every v2 corporate collector (Zacks, Yahoo, SEC, Alpha Vantage, Finnhub) builds events with the shared
id ``corp_event_id(type, symbol, date)`` and stores them through :func:`upsert_merged`, so one
(type, symbol, date) is one row whatever the number of providers:

* ``fields``: a provider's non-null value is kept per field; an incoming non-null value replaces a stored
  one only when the incoming provider ranks at least as high as the provider that supplied it
  (``FIELD_RANK``, lower is more authoritative). ``field_sources`` records who supplied each field.
* ``sources``: union by provider (the newer ``fetched_at`` wins for the same provider).
* ``status``: the stronger status wins (``STATUS_RANK``): reported > confirmed > scheduled/estimated …
* ``time_of_day``: a known value (bmo/amc/dmh) is never replaced by ``unknown`` / ``None``.
* ``date_sources``: provider → ISO date this provider gave for the event (used by reconciliation).

Nothing is invented: a field nobody supplied stays absent.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from awareness.markets.models import CorpEvent, ProviderRef

# Lower = more authoritative for field values.
FIELD_RANK: dict[str, int] = {
    "sec": 0,
    "kap": 0,
    "nasdaq": 1,
    "alphavantage": 2,
    "finnhub": 2,
    "yahoo": 3,
    "zacks": 3,
}
_UNKNOWN_RANK = 9
STATUS_RANK: dict[str, int] = {
    "reported": 0,
    "completed": 0,
    "priced": 1,
    "withdrawn": 1,
    "confirmed": 2,
    "filed": 3,
    "scheduled": 4,
    "estimated": 5,
    "unconfirmed": 6,
}
_KNOWN_TIMES = {"bmo", "amc", "dmh"}


def _rank(provider: str | None) -> int:
    return FIELD_RANK.get(provider or "", _UNKNOWN_RANK)


def _primary_provider(event: CorpEvent) -> str | None:
    best: str | None = None
    for src in event.sources:
        if best is None or _rank(src.provider) < _rank(best):
            best = src.provider
    return best


def _merge_sources(old: Iterable[ProviderRef], new: Iterable[ProviderRef]) -> list[ProviderRef]:
    by_provider: dict[str, ProviderRef] = {}
    for ref in [*old, *new]:
        current = by_provider.get(ref.provider)
        if current is None or ref.fetched_at >= current.fetched_at:
            by_provider[ref.provider] = ref
    return sorted(by_provider.values(), key=lambda r: (_rank(r.provider), r.provider))


def merge_corp_event(existing: CorpEvent | None, incoming: CorpEvent) -> CorpEvent:
    """Merge ``incoming`` (one provider's view) into ``existing`` (the stored row) — pure."""
    in_provider = _primary_provider(incoming)
    in_date_sources = {in_provider: incoming.date.isoformat()} if in_provider else {}
    if existing is None:
        fields = dict(incoming.fields)
        fields.setdefault("field_sources", {})
        for key, value in incoming.fields.items():
            if key not in ("field_sources", "date_sources") and value is not None and in_provider:
                fields["field_sources"][key] = in_provider
        fields["date_sources"] = {**dict(incoming.fields.get("date_sources") or {}), **in_date_sources}
        return incoming.model_copy(update={"fields": fields})

    fields: dict[str, Any] = dict(existing.fields)
    field_sources: dict[str, str] = dict(fields.get("field_sources") or {})
    for key, value in incoming.fields.items():
        if key in ("field_sources", "date_sources") or value is None:
            continue
        holder = field_sources.get(key)
        if key not in fields or fields.get(key) is None or holder is None or _rank(in_provider) <= _rank(holder):
            fields[key] = value
            if in_provider:
                field_sources[key] = in_provider
    fields["field_sources"] = field_sources
    date_sources = dict(fields.get("date_sources") or {})
    date_sources.update(dict(incoming.fields.get("date_sources") or {}))
    date_sources.update(in_date_sources)
    fields["date_sources"] = date_sources

    status = existing.status
    if STATUS_RANK.get(incoming.status, 9) < STATUS_RANK.get(existing.status, 9):
        status = incoming.status
    time_of_day = existing.time_of_day
    if incoming.time_of_day in _KNOWN_TIMES and (time_of_day not in _KNOWN_TIMES or _rank(in_provider) <= _rank(_primary_provider(existing))):
        time_of_day = incoming.time_of_day
    datetime_utc = existing.datetime_utc or incoming.datetime_utc
    if incoming.datetime_utc is not None and _rank(in_provider) < _rank(_primary_provider(existing)):
        datetime_utc = incoming.datetime_utc
    updated_at = max((t for t in (existing.updated_at, incoming.updated_at) if t is not None), default=None)
    return existing.model_copy(
        update={
            "company": existing.company or incoming.company,
            "exchange": existing.exchange or incoming.exchange,
            "symbol": existing.symbol or incoming.symbol,
            "fields": fields,
            "sources": _merge_sources(existing.sources, incoming.sources),
            "status": status,
            "time_of_day": time_of_day,
            "datetime_utc": datetime_utc,
            "updated_at": updated_at,
        }
    )


def upsert_merged(store: Any, events: Sequence[CorpEvent]) -> int:
    """Merge each event into its stored row (same id) and persist. Returns rows written."""
    if not events:
        return 0
    merged: dict[str, CorpEvent] = {}
    for event in events:
        base = merged.get(event.id) or store.get_corp(event.id)
        merged[event.id] = merge_corp_event(base, event)
    return int(store.upsert_corp_events(list(merged.values())) or len(merged))


__all__ = ["FIELD_RANK", "STATUS_RANK", "merge_corp_event", "upsert_merged"]
