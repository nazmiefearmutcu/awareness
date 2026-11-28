# T07 — Market-implied macro expectations (Kalshi) + /calendar/expectations

Spec §5 (`kalshi` row) and `routes.expectations`. Prediction-market ladders give a market-implied expectation
for US releases (CPI, payrolls, unemployment, GDP) and Fed decisions. Public, keyless, documented API.

## Files
- Create `src/awareness/markets/calendar/kalshi.py` with **`KalshiExpectationsCollector`**
- Create `src/awareness/markets/routes/expectations.py` (`def register(router, api)`)
- Create `tests/markets/v2/test_kalshi.py`, fixtures under `tests/markets/fixtures/v2/kalshi/`

## Source
`GET https://api.elections.kalshi.com/trade-api/v2/events?series_ticker=<S>&status=open&with_nested_markets=true`
(verified 200 for `KXCPI`, `KXPAYROLLS`; `KXFED` events exist). Discover the exact series tickers for: CPI m/m,
CPI y/y (core too if present), nonfarm payrolls, unemployment rate, GDP, Fed funds decision — via
`GET /trade-api/v2/series?category=Economics` (or `/series/<ticker>`), verify each, record them in a constant
`SERIES` list with: ticker, econ title regex (to match `EconEvent.title`, e.g. `r"\bCPI\b.*m/m|Consumer Price Index.*(MoM|m/m)"`),
unit (`"%"`, `"K"`, `"bp"`), kind (`"above_ladder"` | `"buckets"` | `"fed_rate"`).
Market fields to use: `ticker`, `subtitle`/`yes_sub_title`, `floor_strike`/`cap_strike`/`strike_type`,
`yes_bid`, `yes_ask`, `last_price` (cents), `close_time`, `volume`, `open_interest`. Price = mid of bid/ask when
both > 0, else last_price; probability = price / 100.

## Computation (pure, tested)
```python
@dataclass
class Expectation:
    provider: str              # "kalshi"
    series: str; event_ticker: str; title: str; close_time: datetime; unit: str
    ladder: list[dict]         # [{"strike": 0.3, "p_above": 0.62}] or buckets [{"low":..,"high":..,"p":..}]
    expected: float | None     # probability-weighted expectation (bucket midpoints) when computable
    median: float | None       # strike where p_above crosses 0.5 (linear interpolation)
    url: str                   # https://kalshi.com/markets/<series lower>/... (event page) or the API url
    volume: int | None
def parse_events(payload: dict, *, series_spec, fetched_at: datetime, url: str) -> list[Expectation]
def monotone_ladder(points) -> list   # enforce non-increasing p_above (pool-adjacent-violators); report if repaired
```
For `fed_rate` series the markets are target-rate outcomes for one meeting: report per-outcome probabilities and
the most likely outcome; `expected` = probability-weighted rate.
Skip events with total volume 0 or fewer than 2 priced markets (note them).

## Storage
- Indicator points: `kalshi:<event_ticker>` (value = median if not None else expected, `meta` = full Expectation
  as JSON-able dict, `source=ProviderRef(provider="kalshi", url=..., fetched_at=...)`, ts = fetched_at floored to
  the minute).
- Attach to matching econ events: for each Expectation, find stored US `EconEvent`s whose title matches the
  series regex and whose `scheduled_at` is within `[close_time - 4 days, close_time + 1 day]`; set
  `market_implied = {provider, series, event_ticker, median, expected, unit, close_time, url, as_of}` via
  `event.model_copy(update=...)` + `store.upsert_econ_events([...])` (NOT store_merge; merge keeps the stored
  market_implied). Note how many events were matched.

## Collector
`name="econ.kalshi"`, `interval_s=1800`, `lock_group=None`; one request per series per run; profile "bot"; a failing
series is a note; all failing → FetchError.

## Route `routes/expectations.py`
`GET /calendar/expectations?series=<csv>&hours=<int default 24*14>` → latest Expectation per event ticker
(from `store.latest_by_prefix("kalshi:")`, filter by series and close_time ≥ now), sorted by close_time; envelope
providers `["econ.kalshi"]`; notes when empty.

## Tests
Parse real fixtures for CPI and payrolls (and Fed if open) → ladder, median, expected; monotone repair;
attach-to-event matching with a tmp store (match + no-match + window edges); route returns data (use FastAPI
TestClient with `awareness.markets.app.create_app(settings, start_runner=False)` and a pre-filled store at
`settings.store_path`).

## Live smoke (required)
Run once against a temporary store; report each series' next event, median/expected, and volume.
