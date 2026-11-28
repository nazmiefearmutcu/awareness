# T06 — Official US schedule (Census) and official actuals (BLS / FRED)

Spec §5. Two collectors in one module: an official schedule source (Census economic indicators) and an actuals
filler that writes official values for released US events that still lack an actual.

## Files
- Create `src/awareness/markets/calendar/official_us.py` with **`CensusIndicatorsCollector`** and **`UsActualsCollector`**
- Create `src/awareness/markets/data/us_series.yaml`
- Create `tests/markets/v2/test_official_us.py`, fixtures under `tests/markets/fixtures/v2/official_us/`

## A. CensusIndicatorsCollector (`name="econ.census"`, `interval_s=21600`, `lock_group="econ"`)
- Schedule: find the official Census economic indicator release calendar for the current year (candidates:
  `https://www.census.gov/economic-indicators/calendar-listview.html` — HTML table of indicator / release date /
  time; verify; honest client). Parse into `EconEvent`s (country "US", currency "USD", title = indicator name as
  Census writes it, scheduled_at = release date + time in America/New_York converted to UTC, provider "census").
  Category/importance via `econ_common.classify(title)`. Keep `[today-7, today+120]`.
- Also read the releases RSS `https://www.census.gov/economic-indicators/indicator.xml` (verified 200, 18 items) only
  to confirm the newest releases; it must not invent schedule rows.
- Merge with `awareness.markets.calendar.economic.store_merge`.

## B. UsActualsCollector (`name="econ.us_actuals"`, `interval_s=1800`, `lock_group="econ"`)
- Select stored US events (`store.query_econ(now-3d, now-15min)`, country "US") with no actual whose title matches a
  mapping in `data/us_series.yaml`. For each, fetch the official series and, if the newest observation is the one
  this release published, write `actual` + `actual_value` (+ unit) through `store_merge` with an incoming
  `EconEvent` that has the SAME id, title, country and scheduled_at as the stored event and
  `sources=[ProviderRef(provider="bls"|"fred", url=..., fetched_at=...)]` (merge rank makes it fill-only).
- `data/us_series.yaml` entries: `pattern` (regex on title, case-insensitive), `source` (`bls`|`fred`), `series`,
  `transform` (`level` | `diff` | `pct_change` | `yoy_pct`), `scale` (e.g. 1 or 0.001), `decimals`, `suffix`
  (`"%"`, `"K"`, `"M"`, `""`), `frequency` (`monthly`|`weekly`|`quarterly`), `lag_periods` (how many periods before
  the release month the reference period is: CPI released in Nov is Oct → 1). Cover at least: CPI m/m (BLS
  CUSR0000SA0, pct_change), core CPI m/m (CUSR0000SA0L1E), CPI y/y (CUUR0000SA0, yoy_pct), core CPI y/y
  (CUUR0000SA0L1E), Nonfarm Payrolls (CES0000000001, diff, suffix K), Unemployment Rate (LNS14000000, level, %),
  Average Hourly Earnings m/m (CES0500000003, pct_change), PPI m/m (WPSFD4, pct_change), Initial Jobless Claims
  (FRED ICSA, level, scale 0.001, suffix K, weekly), Retail Sales m/m (FRED RSAFS, pct_change), Core PCE Price Index
  m/m (FRED PCEPILFE, pct_change), PCE Price Index y/y (FRED PCEPI, yoy_pct), GDP q/q annualised (FRED
  A191RL1Q225SBEA, level, %), Industrial Production m/m (FRED INDPRO, pct_change), Housing Starts (FRED HOUST,
  level, scale 0.001, suffix M, decimals 3), JOLTS Job Openings (FRED JTSJOL, level, scale 0.001, suffix M).
  Verify every series id with a real request before committing (report the check).
- BLS: `POST https://api.bls.gov/publicAPI/v1/timeseries/data/` JSON `{"seriesid": [...], "startyear": "<min(y-1, first year the pending events need)>",
  "endyear": "<y>"}` (keyless v1: max 25 series and 25 requests/day → ONE request per run, all needed BLS series
  together; daily budget tracked in kv `bls.requests:<YYYY-MM-DD>`, stop at 20). `startyear` must reach the comparison base of every pending yoy rule (a January release of CPI (y/y)
  needs December two years back). The POST is sent only while some BLS-mapped event is due: an event whose value was not
  found backs off per event (kv `bls.miss:<event id>`, 30 min doubling, capped at 4 h), so a permanently refused event
  cannot spend the daily budget. With `settings.bls_api_key` use
  `https://api.bls.gov/publicAPI/v2/timeseries/data/` and add `"registrationkey"` (budget 450/day). Use
  `ctx.http.post_json(..., profile="bot")`. BLS `period` "M10" = October; "M13" annual average is ignored.
- FRED: keyless CSV `https://fred.stlouisfed.org/graph/fredgraph.csv?id=<SERIES>&cosd=<YYYY-MM-DD>` (verified 200;
  header `observation_date,<SERIES>`; "." means missing). With `settings.fred_api_key` you may use the official
  JSON API `https://api.stlouisfed.org/fred/series/observations?series_id=..&api_key=..&file_type=json` instead.
- "The newest observation is the one this release published": for monthly series the reference month must be
  `release month - lag_periods`; for weekly claims the reference week ends within the 9 days before the release;
  quarterly GDP: the reference quarter is the previous quarter. Otherwise do nothing (the official source has not
  updated yet) — never write a stale value.
- Display formatting must match how calendars show values: pct → one decimal + "%" (e.g. `0.3%`), K → integer
  thousands with "K" (e.g. `119K`, negative `-12K`), M → `1.234M`.

## Pure functions to expose and test
`load_series_rules(path)`, `match_rule(title, rules)`, `parse_bls_response(payload) -> dict[series, list[(year, month, value)]]`,
`parse_fred_csv(text) -> list[(date, float)]`, `compute_actual(rule, observations, release_date) -> tuple[str, float, str|None] | None`,
`parse_census_calendar(html, *, fetched_at, url, start, end) -> list[EconEvent]`.

## Tests
Real fixtures (one BLS JSON with ≥ 6 series, FRED CSVs for ICSA/RSAFS/PCEPILFE trimmed to 3 years, the Census
calendar HTML). compute_actual for CPI m/m, NFP diff, claims weekly, stale-observation refusal; collector run with a
fake fetcher filling a stored "CPI m/m" event and leaving a not-yet-updated one alone; BLS daily budget respected.

## Live smoke (required)
Run both collectors against a temporary store pre-filled with the last 30 days of US events copied (read-only)
from `C:/Users/Kullanıcı/awareness/data/markets/markets.sqlite` (`econ_events` table; recreate them via
`EconEvent.model_validate_json(doc)`); report how many actuals were filled and 5 examples, and the number of Census
schedule rows for the next 60 days.
