# T08 — Zacks earnings calendar collector

Spec §6. Nasdaq refuses this client (do NOT work around it). Zacks' earnings-calendar data endpoint answers the
honest client and lists every US earnings report per day with time and EPS estimate.

## Files
- Create `src/awareness/markets/calendar/zacks.py` with **`ZacksEarningsCollector`**
- Create `tests/markets/v2/test_zacks.py`, fixtures under `tests/markets/fixtures/v2/zacks/`

## Source (verified 2026-11-28, UA only, 200)
`GET https://www.zacks.com/includes/classes/z2_class_calendarfunctions_data.php?calltype=eventscal&date=<unix ts of the day at 00:00 UTC>&type=1&pagesize=50&_=<same ts>`
returns JavaScript: `window.app_data = { "data" : [ [cell, cell, ...], ... ] };`
Observed row (upcoming day 2026-12-02):
`[<symbol html with rel="NTAP">, <span title="NetApp">NetApp</span>, "32,409", "amc", "2.14", "--", "3.74%", "--", <report link html>]`
- Cell 0: symbol (take the `rel="..."` value or the `hoverquote-symbol` text). Cell 1: company (`title` attr).
  Cell 2: market cap in $M. Cell 3: time: `bmo` / `amc` / `--`.
- **Cells 4–7 semantics are UNVERIFIED** — you must establish them before mapping: fetch a PAST date with many
  reports (e.g. 2026-11-25 and 2026-11-20) and the public page `https://www.zacks.com/earnings/earnings-calendar`
  (column headers), and determine which cell is the consensus estimate, the reported EPS, the surprise and the %
  surprise / ESP / price change (check: surprise% ≈ (reported − estimate)/|estimate|·100 on several rows). Write
  the verified mapping in the module docstring and in your report with the evidence rows. If a column's meaning
  cannot be established, do not store it.
- Robots: check `https://www.zacks.com/robots.txt` allows the path for `*`; if it is disallowed, STOP and report
  BLOCKED.
- Pagesize: verify whether `pagesize` caps rows per day (look for days with > 50 rows; try `pagesize=500`); fetch all
  rows for a day in at most 2 requests.

## API
```python
PROVIDER = "zacks"
def zacks_url(day: date) -> str
def parse_zacks_payload(text: str, *, day: date, fetched_at: datetime, url: str) -> list[CorpEvent]
class ZacksEarningsCollector:
    name = "corp.zacks"; interval_s = 3600 * 3; lock_group = "corp"
    async def run(self, ctx) -> CollectorResult
```
- `CorpEvent(id=corp_event_id("earnings", symbol, day), type="earnings", symbol, company, date=day,
  time_of_day={"bmo","amc"} or "unknown", status="scheduled" for future days / "reported" when a reported EPS is
  present, fields={"eps_estimate", "eps_actual", "eps_surprise", "eps_surprise_pct", "market_cap_musd"} (only verified
  columns), sources=[ProviderRef(provider="zacks", url, fetched_at)])`. Symbols upper-case, `.`→`-`.
- Collector window: `today - 3 days … today + 45 days`, business days only (Mon–Fri), sequential, ≤ 1 request/second
  (the Fetcher paces per host; add `"www.zacks.com": 1.5` is NOT possible from here — just await sequentially).
  Store with `awareness.markets.calendar.corp_merge.upsert_merged(ctx.store, events)`. A failing day → note; all
  failing → FetchError. Stop the run early (note) if 3 consecutive days fail.

## Tests
Real fixtures for one past day and one future day: row counts, a specific symbol's fields, `--` handling, HTML
stripping, BRK.B normalisation if present; collector with a fake fetcher over 3 days; merge with an existing
Yahoo-provided event of the same id keeps both providers (`sources` has 2 entries).

## Live smoke (required)
Run the collector once against a temporary store; report total events in the next 30 days, share with an EPS
estimate, and 5 examples incl. one mega-cap if any is in the window.
