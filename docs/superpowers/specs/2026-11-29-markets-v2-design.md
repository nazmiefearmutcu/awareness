# Awareness Markets v2 — trade-grade data backbone (design)

Date: 2026-11-29 · Status: approved by the owner (session "Awareness veri altyapısı", answers: "Onayla, sonuna
kadar git", unofficial public endpoints "Evet, kullan", optional keys "Evet, isteğe bağlı ekle", split with the
parallel session "İş bölümünü onayla") · Branch: `feat/markets-v2` (from `520a7bb`)

## 1. Why v2

v1 (`2026-11-08-markets-data-backbone-design.md`) set the right contracts, but a live audit on 2026-11-28 measured
that what a trader actually sees is shallow, thinly sourced and stale:

| Area | Measured (live service + read-only SQLite, 2026-11-28) |
| --- | --- |
| News depth | 59.5 % of items have no body; investing.com, Seeking Alpha, CoinDesk, Reuters, Barron's, Nikkei: 100 % empty summary; 26 % of `premium` items have no body. `premium` is driven by publisher tier, not content. |
| News relevance | Keyword `non_finance` hard-reject drops SAP's 10k job cuts, an Iran strike, the Turkish 2027 budget; lifestyle features (Formula 1 sponsorship, German voice actors) get `premium`. Motley Fool / Zacks syndicated on Globe and Mail pass as `standard` with no summary. |
| Corroboration | 5,459 of 5,638 stories are single-source; 2 multi-source stories in the last 7 days. |
| Links | 5.5 % of item URLs are unresolved `news.google.com/rss/articles/…` redirects. |
| Econ calendar | Next 14 days: consensus 0/59, actual 0/59. 1,094 past events still `scheduled`. No NFP/CPI rows. Observances ("Black Awareness Day") listed as events. |
| Corp calendar | Nasdaq refuses this client since 2026-11-09 (TLS-level block). Forward earnings ≈ 0, EPS estimate 0/7, no actual/surprise fields, NVDA 11-17 still `scheduled`. |
| Sentiment | AAPL: 0 entity-sentiment rows in 7 days. BIST key mismatch (THYAO vs THYAO.IS). No put/call, positioning, short volume, insider or crypto-derivatives data. |
| Operations | The service ran only while showme was open: no collection from 2026-11-16 to 2026-11-28. Aggregate feed health misreports (stale legacy rows). |

## 2. Principles (binding)

1. **Honest client only.** Our own descriptive User-Agent (or the per-feed `browser` profile where already
   verified), robots.txt respected, polite per-host pacing. **No TLS impersonation, no spoofed `Origin`/`Referer`,
   no captcha or bot-wall workaround** (owner ruling "TradingView Origin: HAYIR"). A host that answers 401/403/429
   is put into a cooldown and reported in health; it is never circumvented. Nasdaq stays disabled while it refuses.
2. **Unofficial public endpoints allowed** with the honest client and low frequency (owner approval): MQL5
   economic-calendar page, Zacks earnings-calendar AJAX, Yahoo `quoteSummary` (cookie + crumb flow, UA only).
3. **Keyless by default; optional free keys widen coverage** (`AW_MARKETS_ALPHAVANTAGE_API_KEY`,
   `AW_MARKETS_FINNHUB_API_KEY`, `AW_MARKETS_FRED_API_KEY`, `AW_MARKETS_BLS_API_KEY`). Without a key the gap is
   reported (`meta.notes`), never filled.
4. **Nothing invented** (v1 rule stays): unknown stays null; empty is empty; every value carries provenance.
5. **Substance before label.** No item reaches the default news view without real substance (§4.1).
6. **Measured, not claimed.** "Done" means the live acceptance gate (§8) passes against the running service.

## 3. Architecture changes

```
collectors ──► Fetcher (+HostGuard cooldowns) ──► parsers ──► reconcilers ──► MarketsStore ──► API (/v1/markets)
                                                     │
news: feeds → canonical URL (+Google News decode) → enrich (meta description / lead summary / fulltext)
      → origin & auto-generated detection → entities → taxonomy → learned relevance (embeddings + head)
      → sentiment (FinBERT EN + multilingual head) → quality gate v2 (substance contract) → ingest dedup
      → clustering (lexical v1 rules + semantic embeddings) → importance → persist
```

* **HostGuard** (`http.py`): generalises `nasdaq_block.py`. Any 401/403 from a host, or 429 after the retry budget,
  sets `http.blocked:<host>` in kv with a cooldown (403: 6 h, 429: `Retry-After` or 30 min). `Fetcher` raises
  `HostCoolingDown` immediately for a cooling host. Health rows show the reason. Never retried with different
  identity.
* **Pluggable routes**: `api.py` mounts extra routers listed in `awareness.markets.routes.ROUTE_MODULES`
  (`regime`, `positioning`, `symbol`, `status`, `expectations`); each module exposes `build_router(api)`. New
  endpoints are new files.
* **Pluggable collectors**: `scheduler.default_collectors()` keeps its tolerant import list; v2 collectors are
  appended there (import failures are logged, not fatal).
* **ML runtime** (`awareness/markets/ml/`): `Embedder` (`intfloat/multilingual-e5-small`, transformers + mean
  pooling, L2-normalised, lazy, local HF cache, CPU, batch 32) and `SoftmaxHead` (numpy, weights in
  `data/models/*.npz` + JSON metadata: classes, embed model, train/eval metrics, label set version). If the
  embedder cannot load, the pipeline falls back to v1 rules and says so in health (`nlp.embedder`), never silently.
* **Dataset freshness** (`GET /v1/markets/status`): per dataset (`news`, `econ`, `corp`, `filings`, `holidays`,
  `sentiment.market`, `sentiment.positioning`, `sentiment.social`) — newest record time, SLA, verdict
  (`fresh|stale|down`), contributing providers.
* **Health hygiene**: provider rows whose provider id no longer exists in the registry/collector list are pruned at
  startup; feed status uses `last_ok_at` and the newest item date; collector-level failure is only declared when
  the majority of due feeds failed (partial success is `ok` with notes).

## 4. News v2

### 4.1 Substance contract (quality gate v2)

An item's `substance` is computed after enrichment:

* `full` — body ≥ 120 words (extracted or feed-supplied).
* `summary` — no body, but a real summary ≥ 120 characters that is not the title, not boilerplate, not a
  "Read more"/"Continue reading" stub.
* `headline` — anything less.

Visibility rules (labels):

* `headline` items are at most `low`, **except** a tier-1/2 item that belongs to a story with ≥ 2 publishers where
  another member has `summary`/`full` substance: it may be `standard` and the API shows the corroborating member's
  summary as `display_summary` with `summary_source: "corroborating"` and that member's publisher named.
* `premium` requires: substance `full` (or `summary` from a tier-1 official source), learned market relevance
  ≥ 0.6, and either tier ≤ 2 or corroboration ≥ 3.
* Syndicated or auto-generated content (§4.3) is capped at `low` regardless of host tier.
* Learned `offtopic` or `opinion_promo` probability ≥ 0.6 caps at `low`; `offtopic` ≥ 0.8 rejects
  (`learned_offtopic`). The keyword `non_finance` reject remains only when the learned model is unavailable.
* Calendar-like entries (future-dated official pages such as Bank of Canada schedule pages) are rejected as
  `calendar_entry` and never stored as news.

Every rule appends an explainable reason (`substance:headline`, `learned_offtopic:0.86`, `syndicated:motley_fool`).

### 4.2 Enrichment

1. **Google News decode** (`news/gnews_decode.py`): `news.google.com/rss/articles/<id>` → publisher URL via the
   page's `data-n-a-sg`/`data-n-a-ts` and one `batchexecute` (`garturlreq`) call — the same request the page itself
   makes. Cached in kv; at most 1 req/s; on failure the item keeps the redirect URL and gets `unresolved_link`
   (−5, never `premium`).
2. **Meta summary** (`news/enrich.py`): when the feed summary is empty/boilerplate, fetch the article page (own
   publisher host, robots-allowed, honest UA, no bot-wall handling) and take `og:description` /
   `twitter:description` / `meta[name=description]` (≥ 60 chars, not the title). `summary_source: "meta"`.
3. **Lead summary**: when a body exists but the summary is missing/boilerplate, the first 2–3 sentences
   (≤ 400 chars, boilerplate lines removed). `summary_source: "lead"`.
4. Full text keeps v1 rules (non-paywalled tier 1–3, robots) and adds tier-4 primary press releases.

### 4.3 Origin and auto-generated detection (`news/origin.py`)

* Syndication: byline/URL/title markers for Motley Fool, Zacks, Simply Wall St, InvestorPlace, Benzinga,
  MarketBeat, GuruFocus, 24/7 Wall St, Kiplinger, TipRanks, InvestorsObserver → `origin_publisher`, treated as
  tier 4 (`syndicated:<origin>` reason). Globe and Mail / Yahoo / MarketWatch hosts carrying those are covered.
* Auto-generated: MarketWatch "stock outperforms/underperforms competitors", "… shares rise/fall … on (strong|weak)
  trading day", price-page SEO, "stock price today", automated earnings blurbs without body →
  `auto_generated` (cap `low`).

### 4.4 Learned relevance model (`news/relevance.py`)

* Classes (label set v1): `market_moving` (macro data, central banks, fiscal policy, geopolitics with market
  impact, major corporate events: earnings, guidance, M&A, large layoffs, bankruptcies, regulation, ratings,
  commodity supply), `company` (other company news), `markets_analysis` (market wraps and data-backed analysis),
  `opinion_promo` (stock picks, listicles, "should you buy", personal finance, promotion), `offtopic` (lifestyle,
  sports, culture, local non-economic news, human interest), `auto_generated`.
* Training data: ≈ 3,000 stored headlines (title + summary), stratified across publishers, tiers, languages
  (EN/TR) and v1 labels, labelled by LLM agents with a written rubric (`data/models/relevance_rubric.md`); 15 % held
  out. Head = multinomial logistic regression on the 384-d embedding (+ class weights). Ship only if held-out macro
  F1 ≥ 0.75 and `offtopic`/`opinion_promo` precision ≥ 0.8; metrics stored in the metadata JSON and the test suite
  asserts the shipped metadata meets the bar.
* Outputs on every item: `relevance: {class, market, promo, offtopic, model}` where `market` = P(market_moving) +
  P(company) + P(markets_analysis). `finance_relevance` (v1 field) becomes `max(keyword, learned market)` when the
  learned model is available.

### 4.5 Sentiment for every language

FinBERT stays for English. A multilingual sentiment head (same embedder, classes positive/negative/neutral,
LLM-labelled EN+TR headlines, held-out accuracy ≥ 0.75) scores non-English items (replaces the lexicon fallback;
lexicon remains the last resort). Entity sentiment falls back to the item sentiment when the entity is in the
title and no entity sentence was scored, so watchlist symbols mentioned in headlines are never "0 rows".

### 4.6 Clustering and dedup

* Ingest dedup: same publisher + same normalised title within 48 h → one item (the later URL becomes an alias in
  `sources`).
* Semantic match (`news/semantic_cluster.py`): cosine ≥ 0.88 on title+lead embeddings within 36 h, or ≥ 0.82 with a
  shared salient entity, across languages. Combined with v1 lexical rules (union). Stories expose
  `sources[]` (publisher, tier, url, published_at, substance).

### 4.7 Sources

Add (verified live 2026-11-28): Fed monetary & supervision press, BoE speeches, Census economic indicators &
newsroom, EIA Today in Energy, CNBC markets (id 10001147), FT companies, Bloomberg politics, Dow Jones
`feeds.content.dowjones.io/public/rss/RSSMarketsMain` (replaces dead `feeds.a.dj.com` WSJ feeds), Foreks (TR,
tier 3). Remove/disable: stale WSJ/MarketWatch feed URLs, reddit.* (429), nasdaq.markets (403). `treasury.news` →
`profile: browser`. Google News watchlist and topic queries keep allowlisted tier ≤ 3 origins only.

## 5. Economic calendar v2

Providers and roles (value rank: lower wins):

| Provider (`provider` id) | Role | Horizon | Cadence |
| --- | --- | --- | --- |
| `mql5` (MQL5 calendar page, server-rendered inline rows `YYYY.MM.DD HH:MM, CUR, <a href=/en/economic-calendar/{country}/{event}>Title</a>, Actual: …, Forecast: …, Previous: …`, UTC) | schedule + actual + forecast + previous, ~25 countries | current week | 30 min |
| `forexfactory` (weekly JSON) | forecast + previous + impact | current week | 60 min, conditional GET, HostGuard on 429 |
| `bea`, central banks (`fed`,`ecb`,`boe`,`boj`,`tcmb`) | official schedule | months | daily |
| `census` (economic indicators RSS) | official US schedule/releases | weeks | 6 h |
| `bls` (API v1 keyless, v2 with key) and `fred` (keyless CSV `fredgraph.csv?id=`) | official actuals for mapped US series (CPI, core CPI, NFP, unemployment, PPI, retail sales, jobless claims, PCE, GDP …) | released events | after release |
| `kalshi` (public trade API: `KXCPI`, `KXPAYROLLS`, `KXFED`, …) | market-implied expectation attached as `market_implied` | open markets | 30 min |
| `nasdaq` | parser kept, collector disabled while HostGuard reports a block | — | — |

Value rank: `mql5` 0, `nasdaq` 1, `forexfactory` 2, `bls`/`fred` 0 for `actual` only, `bea` 3. Schedule rank keeps
officials first.

**Reconciliation** (`calendar/econ_reconcile.py`, every 30 min): an event whose `scheduled_at` is > 2 h past and has
no actual gets a targeted refresh (MQL5 week page, BLS/FRED for mapped US series); after 48 h without an actual it
becomes `status: "actual_unavailable"` with a note — never silently `scheduled`. Observances/holidays coming from
calendar feeds (title rules + importance 1 + no values) move to holidays and are excluded from econ queries.
`surprise_z` = surprise / stdev of that series' historical surprises when ≥ 6 past surprises exist.

**Acceptance**: next 7 days, importance-3 events in MQL5 countries: forecast filled ≥ 80 %; past 7 days, importance
≥ 2: no `scheduled` older than 48 h; US NFP and CPI present when scheduled in the window.

## 6. Corporate calendar v2

| Provider | Role |
| --- | --- |
| `zacks` (earnings AJAX `z2_class_calendarfunctions_data.php?calltype=eventscal&date=<unix>&type=1`) | US earnings by day: symbol, company, market cap, time (bmo/amc), EPS estimate, reported EPS, surprise — column semantics verified against a past date before use | 
| `yahoo` (`quoteSummary` `calendarEvents`,`earnings`,`earningsHistory`) | per-symbol earnings date (+ `isEarningsDateEstimate`), EPS/revenue avg/low/high, ex-dividend/dividend dates, EPS history (actual vs estimate) — watchlist + symbols with events in the window, ≤ 1 req/s |
| `sec` (submissions 8-K item 2.02 + `acceptanceDateTime`; companyconcept `EarningsPerShareDiluted`) | "reported" confirmation and timestamp; EPS actual cross-check |
| `alphavantage` (optional key) | `EARNINGS_CALENDAR` 3-month CSV with estimates; `IPO_CALENDAR` |
| `finnhub` (optional key) | earnings and IPO calendar |
| `kap` (other session) | BIST disclosures, expected report deadlines |
| `nasdaq` | parser kept; collector disabled while blocked |

Model additions (`CorpEvent`): `status` gains `reported` and `unconfirmed`; earnings `fields` standardise
`eps_estimate`, `eps_estimate_low/high`, `eps_actual`, `eps_surprise`, `eps_surprise_pct`, `revenue_estimate`,
`revenue_actual`, `num_estimates`, `fiscal_period`, `date_confirmed` (bool), `date_sources` (provider → date),
`date_conflict` (bool). **Reconciliation** (`calendar/corp_reconcile.py`): same (type, symbol) within ±3 days from
different providers merge into one event; disagreeing dates set `date_conflict` and keep the most authoritative
(SEC > Yahoo confirmed > Zacks > Yahoo estimate); a past `scheduled` earnings event becomes `reported` when an 8-K
2.02 or reported EPS exists, else `unconfirmed` after 2 days. **Acceptance**: next 30 days ≥ 500 US earnings
events, ≥ 60 % with EPS estimate; watchlist symbols each have a next earnings date or an explicit "none announced"
note; no past earnings left `scheduled`.

## 7. Sentiment v2

### 7.1 Market regime (`GET /v1/markets/sentiment/regime`)

Components (indicator id → provider), each with value, as_of, 1y percentile, 252d robust z, stale flag:
CNN F&G (`cnn.fng`), VIX/VIX3M ratio (`cboe.vix_term`), CBOE put/call total/equity/index (`cboe.pc.*`, from the
public daily market-statistics page, backfilled by date), SKEW and VVIX (`cboe.skew`, `cboe.vvix`), HY OAS
(`fred.BAMLH0A0HYM2`), NFCI (`fred.NFCI`), St. Louis stress (`fred.STLFSI4`), 10y–2y (`fred.T10Y2Y`), crypto F&G.
Composite **risk appetite 0–100** = mean of sign-aligned component percentiles (only fresh components count; the
response lists which were used). Labels: <20 extreme fear … >80 extreme greed.

### 7.2 Positioning (`GET /v1/markets/sentiment/positioning`)

* CFTC COT (Socrata TFF / disaggregated / legacy): net non-commercial or leveraged-funds positioning and 3y
  percentile for ES, NQ, ZN, ZB, CL, GC, SI, HG, 6E, 6J, 6B, BTC futures (weekly).
* FINRA daily short sale volume (`CNMSshvolYYYYMMDD.txt`): short-volume ratio per symbol, 20-day mean, z.
* Crypto derivatives: Binance fapi funding, open interest history, global and top-trader long/short, taker ratio;
  Bybit funding and account ratio; Deribit DVOL and put/call open-interest ratio for BTC/ETH (+SOL where listed).

### 7.3 Per-symbol card (`GET /v1/markets/sentiment/symbol/{symbol}`)

Sections, each with provenance, as_of and `available: false` + reason when missing:
news tone (count, weighted mean, 24 h momentum z vs 30 d, dispersion, top 5 headlines with substance), social
(StockTwits bull/bear share + message volume when the honest client is answered, tradestie WSB comments +
sentiment, ApeWisdom rank/mentions/24 h change), short volume (FINRA ratio vs 20 d), insider (SEC Form 4 net
shares/value 90 d from the daily index), positioning for crypto symbols (§7.2), attention (Wikipedia pageviews
z), plus a transparent composite (equal-weight mean of available z-scores, clipped ±3, with component list).
Symbol normalisation: `THYAO` ≡ `THYAO.IS`, `BRK.B` ≡ `BRK-B`, `BTC` ≡ `BTCUSDT` for derivatives.

## 8. Live acceptance gate (`scripts/acceptance_live.py`)

Runs against `http://127.0.0.1:8086` after a warm-up and prints PASS/FAIL per check with numbers; exit code ≠ 0 on
any FAIL. Checks (24 h unless stated):

1. Default `/news`: every item has substance `full|summary` or a corroborating summary; 0 items with learned
   `offtopic|opinion_promo` ≥ 0.6; 0 `news.google.com` URLs; ≥ 12 distinct publishers; ≥ 40 items.
2. Stories: ≥ 20 % of the top 50 stories by importance have ≥ 2 publishers.
3. Econ: §5 acceptance numbers. 4. Corp: §6 acceptance numbers.
5. Sentiment: `/sentiment/regime` has ≥ 6 fresh components; `/sentiment/symbol/{s}` for every watchlist symbol
   returns ≥ 3 available sections; `THYAO` and `THYAO.IS` return the same news-tone count.
6. `/status`: no dataset `down`; `/health` lists no provider id unknown to the registry/collectors.

## 9. Out of scope (here) / owned elsewhere

showme consumers, packaging Awareness into the installer, KAP (parallel session, per the owner-approved split);
Nasdaq circumvention (forbidden); paywall circumvention; X/Twitter scraping; token-unlock calendars (no honest
keyless source verified).

## 10. Testing

Unit tests per parser with recorded payloads (`tests/markets/fixtures/v2/…`, captured live 2026-11-28/29), contract
tests per endpoint, model-metadata tests (§4.4/§4.5 bars), the existing 727-test suite stays green, and the live
gate (§8). No test hits the network.
