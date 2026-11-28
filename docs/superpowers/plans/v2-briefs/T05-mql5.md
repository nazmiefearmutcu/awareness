# T05 — MQL5 economic calendar collector

Spec §5. MQL5's public economic-calendar page is server-rendered and carries actual / forecast / previous for
~25 countries (owner approved this unofficial public source; honest client only).

## Files
- Create `src/awareness/markets/calendar/mql5.py` with collector class **`Mql5CalendarCollector`**
- Create `tests/markets/v2/test_mql5.py`, fixtures under `tests/markets/fixtures/v2/mql5/`

## Source (verified 2026-11-29 with the bot UA `MarketsSettings().bot_user_agent`, 200, robots allows the path)
`GET https://www.mql5.com/en/economic-calendar` → inside `<div class="ec-table__body" id="economicCalendarTable">`
one element per event:
```html
<div class="ec-table__item ec-table__item_inline">2026.11.22 21:45, NZD, <a href="/en/economic-calendar/new-zealand/retail-sales-qq">Retail Sales q/q</a>, Actual: 2.2%, Forecast: -0.2%, Previous: -0.4%</div>
<div class="ec-table__item ec-table__item_inline">2026.11.23 00:00, JPY, Labour Thanksgiving Day</div>
```
- Times are UTC (verified: NZ retail sales 21:45 UTC = 10:45 NZDT next day). Rows without an `<a>` are holidays /
  observances → skip them (count them in a note). Any of Actual/Forecast/Previous may be missing.
- Country comes from the link's first path segment (`new-zealand`), not the currency (EUR rows are FR/DE/IT/ES/EU).
- The page covers about one week (seen: 2026-11-22 … 2026-11-30). Investigate (honestly, from links on the page
  itself) whether a server-rendered page for the NEXT week or a date range exists (e.g. a "next week" link or a
  documented query parameter). If one exists and returns the same inline rows, fetch it too (max 2 pages per
  run). Report what you found; do NOT call undocumented JSON/XHR endpoints that the page loads with special
  headers.

## API (binding)
```python
MQL5_URL = "https://www.mql5.com/en/economic-calendar"
PROVIDER = "mql5"
COUNTRY_SLUGS: dict[str, str]   # slug -> ISO-2 ("european-union" -> "EU", "united-kingdom" -> "GB", "south-korea" -> "KR", ...)
@dataclass(frozen=True)
class Mql5Row:
    when: datetime; currency: str; country: str; title: str; slug: str; actual: str | None; forecast: str | None; previous: str | None
def parse_mql5_rows(html: str) -> tuple[list[Mql5Row], dict[str, int]]   # (rows, counters: holidays, unknown_country, malformed)
def to_econ_events(rows: list[Mql5Row], *, fetched_at: datetime, url: str) -> list[EconEvent]
class Mql5CalendarCollector:
    name = "econ.mql5"; interval_s = 1800; lock_group = "econ"
    async def run(self, ctx) -> CollectorResult
```
- `EconEvent` fields: `id=event_id(country, title, when)` (from `awareness.markets.calendar.econ_common`),
  `country`, `currency`, `title` (HTML-unescaped, e.g. `S&amp;P` → `S&P`), `category`/`importance` from
  `econ_common.classify(title)`, `scheduled_at=when`, `all_day` when time is 00:00 and there are no values,
  `actual/forecast/previous` display strings via `econ_common.display`, numeric values and unit via
  `econ_common.parse_value` / the first non-null unit, `sources=[ProviderRef(provider="mql5", url=page url, fetched_at)]`.
  Leave `status` default (merge/finalize derives it).
- Collector: `res = await ctx.http.get(MQL5_URL, profile="bot")`; parse; if 0 rows parsed raise
  `FetchError(MQL5_URL, res.status, "no calendar rows parsed (layout changed?)")`; merge with
  `store_merge(ctx, events, start, end, now)` where `(start, end) = padded_bounds(events)` from
  `awareness.markets.calendar.economic`. Notes: counts of holidays skipped, unknown countries (list slugs).
- Unknown country slugs are skipped and listed in the note — never guessed. Map every slug present in the
  fixture; include at least: united-states, euro-area/european-union, germany, france, italy, spain,
  united-kingdom, japan, china, canada, australia, new-zealand, switzerland, sweden, norway, south-korea, india,
  brazil, mexico, south-africa, singapore, hong-kong, and any others on the page.

## Tests
On the real fixture: row count, a specific row (NZ Retail Sales q/q actual "2.2%" → actual_value 2.2, unit "%"),
EUR country mapping (france row → FR), holiday skipped, HTML entity title, events have provenance, ids stable.
Collector run with a fake fetcher + tmp store: events stored and queryable via `store.query_econ`; a second run is
idempotent (0 changed); layout-changed page raises FetchError.

## Live smoke (required)
Run the collector once against a temporary store; report rows, countries, how many upcoming (next 7 days)
importance-3 events have a forecast, and whether a next-week page exists.
