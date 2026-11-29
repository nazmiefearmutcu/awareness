"""FRED release calendar: parsing real pages and mapping releases to calendar events."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from awareness.markets.calendar.fred_calendar import RELEASES, parse_fred_calendar, to_events

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "v2" / "fred_calendar"


def test_first_page_parses_days_times_and_repeated_blank_times() -> None:
    rows, has_next = parse_fred_calendar((FIX / "page1.html").read_text(encoding="utf-8"))
    assert has_next
    assert rows, "rows parsed"
    first = rows[0]
    assert first[0] == datetime(2026, 11, 30, 7, 0, tzinfo=UTC)  # 1:00 am Central = 07:00 UTC
    names = [n for _, n in rows]
    assert "Euro Short Term Rate" in names
    # a blank time cell repeats the previous time (SOFR rows share 7:00 am Central)
    first_day = [(t, n) for t, n in rows if t.date() == first[0].date()]
    sofr = [t for t, n in first_day if n in ("SOFR Averages and Index Data", "Secured Overnight Financing Rate Data")]
    assert len(sofr) == 2 and sofr[0] == sofr[1]


def test_mapped_releases_become_us_events_with_provenance() -> None:
    rows = [
        (datetime(2026, 12, 4, 13, 30, tzinfo=UTC), "Employment Situation"),
        (datetime(2026, 12, 10, 13, 30, tzinfo=UTC), "Consumer Price Index"),
        (datetime(2026, 12, 1, 7, 0, tzinfo=UTC), "Euro Short Term Rate"),
    ]
    events = to_events(rows, fetched_at=datetime(2026, 11, 29, tzinfo=UTC), url="https://fred.example")
    titles = sorted(e.title for e in events)
    assert "Nonfarm Payrolls" in titles and "CPI m/m" in titles
    assert len(events) == len(RELEASES["Employment Situation"]) + len(RELEASES["Consumer Price Index"])
    nfp = next(e for e in events if e.title == "Nonfarm Payrolls")
    assert nfp.country == "US" and nfp.importance == 3 and nfp.sources[0].provider == "fredcal"
    assert nfp.forecast is None and nfp.actual is None  # schedule only: nothing invented
