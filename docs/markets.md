# Awareness Markets — the data backbone of showme

`awareness.markets` turns Awareness into the single owner of every text, event and sentiment data
responsibility of the showme trade terminal: quality-gated, **sourced** news clustered into stories,
financial sentiment, economic and corporate calendars, holidays and trading sessions, SEC filings and
market-sentiment indicators. Everything is keyless and every record carries provenance.

Design: [`superpowers/specs/2026-11-08-markets-data-backbone-design.md`](superpowers/specs/2026-11-08-markets-data-backbone-design.md).

## Run

```bash
python -m awareness.markets.app            # or: awareness-markets (after pip install -e .)
# API + collectors on http://127.0.0.1:8086 ; --no-runner serves the API only
```

showme starts it automatically on first use when `SHOWME_AWARENESS_HOME` (default `~/awareness`) has a
virtualenv. Data lives in `data/markets/markets.sqlite` (SQLite WAL + FTS5); service log in
`data/markets/service.log`.

## What is collected (all keyless)

| Area | Providers | Cadence |
| --- | --- | --- |
| News | ~90 curated RSS/Atom feeds from ~70 publishers (tier 1 official/wires … tier 5 community), Google News for the watchlist (only allowlisted tier ≤ 3 origins), Reddit | 2–15 min per feed |
| Economic calendar | Nasdaq economic events (actual/consensus/previous), ForexFactory (impact), BEA official release dates, Fed/ECB/BoE/BoJ meeting pages, TCMB PPK schedule (official 2026 policy document) | 30 min – 24 h |
| Corporate calendar | Nasdaq earnings (BMO/AMC, EPS estimate), dividends, splits, IPOs (priced/upcoming/filed/withdrawn) | 1 h |
| Filings | SEC EDGAR latest filings (8-K items decoded, 10-Q/10-K/S-1/6-K/20-F/SC 13D/G/Form 4) | 5 min |
| Holidays & sessions | Nager.Date public holidays (20 countries), `exchange_calendars` closures, early closes, lunch breaks | daily / offline |
| Market sentiment | CNN Fear & Greed (+7 components), crypto Fear & Greed, CBOE VIX/VIX9D/VIX3M, ApeWisdom social buzz, GDELT tone | 30 min – 6 h |

## News pipeline

parse → canonical URL → optional full text (non-paywalled tier 1–3, robots-respecting) → entities
(tickers, crypto, FX, commodities, indices, countries, central banks, people, BIST; EN + TR) → taxonomy
(asset classes, topics, finance relevance) → FinBERT sentiment (item + per entity; lexicon fallback) →
quality gate (hard rejects + explainable 0–100 score: premium / standard / low / rejected) → story
clustering (syndication collapse, corroboration count) → importance (0–100).

Default views show only **premium** and **standard** items. Every verdict lists its reasons
(`quality_reasons`), so a hidden item is always explainable.

## HTTP API (`/v1/markets`)

Envelope `{"data": …, "meta": {generated_at, count, providers[{provider,status,last_ok_at,last_error}], filters, notes}}`.

| Endpoint | Notes |
| --- | --- |
| `GET /news` | `symbols, countries, topics, asset_classes, publishers, content_types, min_quality, min_importance, since, until, hours, q (FTS), story (collapse), limit, cursor` |
| `GET /news/{id}` | detail + story with all corroborating sources |
| `GET /stories` | clustered stories with lead item |
| `GET /sentiment/entity/{id}` | `window 1d/7d/30d`, `bucket 1h/1d` — series, momentum z, dispersion, headlines, GDELT tone |
| `GET /sentiment/market` | CNN F&G (+components, history), crypto F&G, VIX term structure, social buzz |
| `GET /sentiment/social` | ApeWisdom stocks/crypto + Reddit 24 h volume |
| `GET /calendar/economic` | `from, to, countries, min_importance, categories, status` |
| `GET /calendar/corporate` | `from, to, types (earnings,dividend,split,ipo,filing), symbols` |
| `GET /calendar/holidays` | `from, to, countries, exchanges` |
| `GET /calendar/sessions` | `exchange (MIC), from, to` — open/close/lunch break, early closes |
| `GET /filings` | `symbols, forms, days (1–400), material_only` — with `symbols`, backfills each company's own SEC submissions history first (see below) |
| `GET /sources`, `GET /health` | registry with per-feed health; provider freshness, counts, runner state |
| `GET/POST /watchlist`, `POST /collect/{name}` | watchlist drives Google News / GDELT; manual collector trigger |

**Filing history per symbol.** The EDGAR "latest filings" feed only holds what the service has seen since it started. When `/filings` is called with `symbols`, Awareness also fetches each company's `data.sec.gov/submissions` JSON (keyless, SEC user agent, at most 10 companies per request, sequential) and stores its last 400 days of tracked forms (the `FORMS` list plus `/A` amendments), with 8-K items decoded the same way. Each CIK is refetched at most every 6 hours, and the two sources share event ids so they de-duplicate. Symbols without a CIK, and failed fetches, are reported in `meta.notes`; the health of this backfill is the `corp.sec_submissions` provider. Calls without `symbols` fetch nothing.

## Honesty rules

* Nothing is invented: unknown fields stay null, a failing provider raises and is recorded in health.
* Responses always say which providers fed them and whether they are stale (`meta.providers`, `meta.notes`).
* Empty is reported as empty (200 with notes), never padded with sample rows.

## Configuration (`AW_MARKETS_*`)

`DATA_DIR`, `HOST` (127.0.0.1), `PORT` (8086), `AUTOSTART_RUNNER` (true), `SENTIMENT_BACKEND`
(auto|finbert|lexicon), `FULLTEXT` (true), `MAX_ITEM_AGE_DAYS` (7), `NEWS_RETENTION_DAYS` (120),
`WATCHLIST`, `HOLIDAY_COUNTRIES`, `EXCHANGES`, `SEC_USER_AGENT` (add your contact address here if you want;
the default is a generic descriptive agent), `API_KEY` (optional bearer for POST endpoints). Static
configuration (publishers, taxonomy, entities, importance rules, curated central-bank schedules) lives in
`src/awareness/markets/data/`.

## Tests

```bash
pytest tests/markets -q          # unit + contract + real-component integration (recorded payloads, no network)
```

## v2 (2026-11-29) — trade-grade data

Design: [`superpowers/specs/2026-11-29-markets-v2-design.md`](superpowers/specs/2026-11-29-markets-v2-design.md).
Source policy: honest client only (our own User-Agent, robots.txt, polite pacing); no TLS impersonation, no spoofed
`Origin`/`Referer`, no captcha or bot-wall workarounds. A host that refuses (3 consecutive 401/403, or 429 past the
retry budget) cools down (`http.blocked:<host>` in kv, listed in `/status`) and is never worked around. Nasdaq
refuses this client and stays paused.

**News.** Every item carries `substance` (`full` body ≥ 120 words, `summary` ≥ 120 real characters, or `headline`),
`summary_source` (`feed`, `meta` article-page description, `lead` first sentences of the body, `corroborating`),
`relevance` (learned: class, market, promo, offtopic — multilingual-e5-small + a softmax head trained on labelled
headlines), `origin_publisher` (syndicated Motley Fool / Zacks / … copies), `resolved_from` (decoded Google News
redirect). Headline-only items are `low` unless a tier 1–2 item is corroborated by a member with substance, whose
summary the API returns as `display_summary` (+ `display_summary_publisher`). Premium needs depth, learned market
relevance ≥ 0.6 and tier ≤ 2 or corroboration ≥ 3. Same-publisher re-posts within 48 h are rejected as duplicates;
stories cluster lexically and semantically (cross-language) and expose `sources[]`.

**Economic calendar.** MQL5 (actual/forecast/previous, ~25 countries), ForexFactory, official schedules (BEA,
Census, central banks), official actuals (BLS API, FRED CSV) and Kalshi market-implied expectations
(`market_implied`). `econ.reconcile` turns numeric releases with no actual 48 h after release into
`actual_unavailable`, sets `consensus_source` and `surprise_z`. Observances are category `holiday` and excluded by
default; rows carry `is_past`.

**Corporate calendar.** Zacks (daily US earnings with EPS estimate / reported EPS / surprise), Yahoo quoteSummary
(when it answers the honest client), SEC (8-K item 2.02 → `reported` with acceptance time, XBRL diluted EPS),
SEC daily index IPO pipeline (S-1/F-1 filed, 424B1/424B4 priced, RW withdrawn; already-listed issuers' filed
registrations hidden unless `include_listed=true`), optional Alpha Vantage / Finnhub keys. `corp.reconcile` merges
±3-day multi-provider earnings (`date_conflict`), settles past events to `reported`/`unconfirmed`, flags `stale`
upcoming rows.

**Sentiment.** `/sentiment/regime` (explainable 0–100 risk-appetite index from CNN F&G, VIX/VIX3M, CBOE put/call,
SKEW, VVIX, HY OAS, NFCI, STLFSI; crypto positioning per coin), `/sentiment/positioning` (CFTC COT, CBOE put/call,
FINRA short volume, Binance/Bybit/Deribit derivatives), `/sentiment/symbol/{symbol}` (news tone, social, short
volume, insider Form 4, positioning, attention, transparent composite), `/sentiment/social` per-symbol polarity
(`symbols[]`). `THYAO` ≡ `THYAO.IS`, `BRK.B` ≡ `BRK-B`, `BTCUSDT` ≡ `BTC` everywhere.

**Other endpoints.** `/status` (dataset freshness verdicts + cooling hosts; the NLP backend block is in `meta.nlp`, see
"NLP backends"), `/health` (its NLP block is in `data.nlp`), `/calendar/expectations` (Kalshi),
`/earnings/history/{symbol}` (SEC 8-K 2.02 + EPS, Zacks/Yahoo history, KAP financial reports for `.IS`).

**Optional keys** (`AW_MARKETS_*`): `ALPHAVANTAGE_API_KEY`, `FINNHUB_API_KEY`, `FRED_API_KEY`, `BLS_API_KEY`.
ML: `EMBED_MODEL` (default `intfloat/multilingual-e5-small`), `ML_ENABLED`.

**Acceptance.** `python scripts/acceptance_live.py` checks the live service against the spec §8 thresholds.

**Stories.** `/stories` lists stories of items published in the window at the default floor, ordered by
`latest_published_at` (newest member). `corroboration` counts independent sources: a syndicated copy counts as its
origin and verbatim-identical headlines across outlets (wire copies) count once. Semantic joins need cosine ≥ 0.92
(≥ 0.90 with a shared market entity) to a member AND ≥ 0.90 to the story centroid, so stories cannot chain.
News rows, story leads and `/news/{id}` carry `story_size` (members recorded on the story, copies included) and
`story_corroboration` (independent sources — show this as "N sources"). `GET /stories/{story_id}` returns one
story with `latest_published_at`, its lead and its members newest first (`include_rejected=true` adds rejected ones).

**Calendar details.** FRED's public release calendar (`econ.fred_calendar`) supplies the US schedule beyond the
current week (BLS refuses this client). MQL5 publishes one week at a time, so next week's forecasts appear when it
rolls over. Rows only a paused provider backs with a copy older than 7 days carry `stale: true`. Zacks reads its
date stamp in US Central time, so each day is requested at 12:00 UTC.

**Known limits (2026-11-29).** Nasdaq (TLS fingerprint block) and Yahoo (429 on the crumb) refuse the honest
client and stay paused; StockTwits sits behind a Cloudflare challenge and is not scheduled; GDELT rate-limits
(cooldown honoured). Learned heads: reject precision 0.92, 6-class macro F1 0.67, sentiment accuracy 0.70
(`data/models/training_report.json`).

**Dividends and splits.** `corp.zacks_actions` reads Zacks' dividend (by ex date: `amount` per payment, `yield_pct`,
`pay_date`) and split (`ratio`, `kind` forward/reverse) calendars for the next 30 days; ids match the Nasdaq parser's,
so overlapping rows merge. KAP dividend/bonus events come from disclosure detail pages; stored disclosures never read
are swept within the per-run detail budget. `GET /quality/gate?hours=24` reports what the news gate did (counts by
label, reason keys of held-back and rejected items).

### NLP backends (`nlp`)

`GET /v1/markets/health` returns the block in `data.nlp`; `GET /v1/markets/status` returns it in `meta.nlp`; `/healthz`
returns `nlp_degraded`. The block says which backends are actually running, so a silent fallback is visible:

```json
{
  "pipeline": "ready | building | unavailable | off",
  "pipeline_error": "string | null",
  "sentiment": {"requested": "auto | finbert | lexicon", "active": "finbert:ProsusAI/finbert | lexicon:aw-fin-1 | null",
                "fallback": false, "fallback_reason": "string | null"},
  "learned": {"state": "disabled | not_loaded | ready | unavailable", "model": "aw-learned:multilingual-e5-small:v1 | null",
              "embed_model": "intfloat/multilingual-e5-small | null", "error": "string | null"},
  "degraded": false,
  "reasons": [{"code": "pipeline_unavailable | sentiment_fallback | learned_unavailable", "message": "string"}]
}
```

`degraded` is true exactly when `reasons` is non-empty; each reason is one of `pipeline_unavailable` (the news
pipeline failed to build), `sentiment_fallback` (FinBERT is not active, so sentiment is lexicon-based) and
`learned_unavailable` (the embedder or relevance head did not load). `building`, `off`, `not_loaded` and `disabled`
are not degraded: a first run that is still downloading models is not broken. `/status` also adds one note per
reason to `meta.notes`. Reading the block never loads the embedder. The exception text inside `pipeline_error`,
`learned.error`, `sentiment.fallback_reason` and the reason messages is one line (newlines collapsed), and its
message part is capped at 300 characters, followed by `…` when cut; the `Type: ` prefix is added in front of it.
