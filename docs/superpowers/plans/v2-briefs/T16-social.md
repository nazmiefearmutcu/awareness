# T16 — Per-symbol social sentiment (tradestie WSB, StockTwits if the honest client is answered) and attention

Spec §7.3 (social, attention). The parallel session requested per-symbol social polarity for showme SOSC/XSEN.

## Files
- Create `src/awareness/markets/sentiment/social.py` with **`TradestieCollector`** and **`StockTwitsCollector`**
  (attention is part of `TradestieCollector`'s module but its own function `collect_wikipedia_attention`, run by a
  third class **`WikipediaAttentionCollector`** in the same file — it is not pre-registered; ALSO append nothing to
  the scheduler: instead expose it and mention it in the report; the integrator will register it).
- Create `tests/markets/v2/test_social.py`, fixtures under `tests/markets/fixtures/v2/social/`

## A. tradestie (keyless, verified 200)
`GET https://tradestie.com/api/v1/apps/reddit` → list of `{"no_of_comments", "sentiment" ("Bullish"|"Bearish"),
"sentiment_score", "ticker"}` (top ~50 WSB tickers, daily). Optional `?date=YYYY-MM-DD` for history (verify).
Indicator `social.wsb:<TICKER>` value = sentiment_score, meta {comments, sentiment}, ts = date 00:00 UTC (the day
the list refers to; verify from the API docs/date parameter). `name="sent.tradestie"`, `interval_s=21600`.
Backfill the last 30 days once if the date parameter works (one request per day).

## B. StockTwits (honest client only)
`GET https://api.stocktwits.com/api/2/streams/symbol/<SYMBOL>.json` (an earlier probe got 200 with 30 messages).
- Use the bot UA. If the response is a Cloudflare challenge (HTML, 403, `cf-mitigated`) or 403/429: record failure,
  stop the run (FetchError) — NO workaround, no other UA juggling, no cookies.
- From the 30 most recent messages: `entities.sentiment.basic` ∈ {"Bullish","Bearish"} counts → bull_share =
  bull / (bull + bear) (None when bull+bear < 5), messages count, newest/oldest message time → message rate per hour.
- Indicator `social.stocktwits:<SYMBOL>` value = bull_share (skip the point when None but keep a note), meta
  {bullish, bearish, messages, window_hours, rate_per_hour}, ts = fetch time floored to the hour.
- Symbols: watchlist equities + crypto as `BTC.X`, `ETH.X`, `SOL.X` (StockTwits crypto convention; store under the
  plain base id `BTC`). ≤ 1 request / 2 s; cap 40 symbols per run. `name="sent.stocktwits"`, `interval_s=3600`.

## C. Wikipedia attention (keyless, documented REST API; send the bot UA — Wikimedia requires a descriptive UA)
`GET https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/all-access/user/<Title>/daily/<YYYYMMDD>/<YYYYMMDD>`.
Title mapping for the watchlist: a YAML in your module dir is NOT allowed (data files only under `data/`) → create
`src/awareness/markets/data/wiki_titles.yaml` mapping symbol → article title (AAPL: Apple_Inc., MSFT: Microsoft,
NVDA: Nvidia, AMZN: Amazon_(company), GOOGL: Alphabet_Inc., META: Meta_Platforms, TSLA: Tesla,_Inc., AVGO: Broadcom,
JPM: JPMorgan_Chase, BRK-B: Berkshire_Hathaway, BTC: Bitcoin, ETH: Ethereum, SOL: Solana_(blockchain_platform), SPY,
QQQ: omit). Indicator `attention.wiki:<SYMBOL>` daily views. Backfill 120 days first time. `name="sent.wiki_attention"`,
`interval_s=43200`.

## Pure functions
`parse_tradestie(payload, *, day, fetched_at, url)`, `parse_stocktwits(payload, *, symbol, fetched_at, url)`,
`is_challenge(result)`, `parse_pageviews(payload, *, symbol, fetched_at, url)`.

## Tests
Real fixtures (tradestie list, one StockTwits AAPL stream, one pageviews response; and a captured or minimal
Cloudflare-style 403 HTML body if you can obtain one honestly — otherwise construct only the status/headers in the
fake response, not a fake body); challenge detection stops the run; bull_share math; collectors with fake fetchers.

## Live smoke (required)
Run all three once on a temp store; report WSB top 5, StockTwits availability (answered or challenged) and bull
shares, and 7-day average views per watchlist symbol.
