"""GET /calendar/expectations: market-implied macro odds from Kalshi (v2 T07).

Returns the latest stored expectation per Kalshi event, for events that have not closed yet and close within
``hours`` from now. ``series`` is an optional comma-separated filter on the series ticker (e.g. ``KXCPI,KXU3``).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Query

from awareness.markets.calendar.kalshi import INDICATOR_PREFIX, SPEC_BY_TICKER

DEFAULT_HOURS = 24 * 14
MAX_HOURS = 24 * 400


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def register(router: Any, api: Any) -> None:
    @router.get("/calendar/expectations")
    def calendar_expectations(
        series: str | None = None,
        hours: int = Query(default=DEFAULT_HOURS, ge=1, le=MAX_HOURS),
    ) -> dict[str, Any]:
        now = api.now()
        horizon = now + timedelta(hours=hours)
        wanted = {s.strip().upper() for s in (series or "").split(",") if s.strip()}
        rows: list[tuple[datetime, dict[str, Any]]] = []
        for point in api.get_store().latest_by_prefix(INDICATOR_PREFIX):
            meta = point.meta or {}
            ticker = str(meta.get("series") or "")
            if wanted and ticker.upper() not in wanted:
                continue
            close = _parse(meta.get("close_time"))
            if close is None or close < now or close > horizon:
                continue
            row = dict(meta)
            row["value"] = point.value
            row["as_of"] = point.ts.isoformat()
            row["series_label"] = SPEC_BY_TICKER[ticker].label if ticker in SPEC_BY_TICKER else None
            rows.append((close, row))
        rows.sort(key=lambda pair: pair[0])
        data = [row for _, row in rows]
        notes = [] if data else ["no open Kalshi expectations inside the requested window"]
        return api.envelope(
            data,
            providers=["econ.kalshi"],
            filters={"series": series, "hours": hours},
            notes=notes,
        )
