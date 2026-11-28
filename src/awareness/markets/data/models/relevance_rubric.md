# Labelling rubric — news relevance (label set v1) and market sentiment

Used to label stored headlines (title + summary) for the learned relevance and sentiment heads
(`relevance_head`, `sentiment_head`). Judge as a professional trader scanning a terminal feed: "Would I want this
line in my market news feed?" Labels are about the CONTENT, not the publisher's reputation.

## relevance (exactly one)
- `market_moving` — likely to move or explain prices of a market, sector, currency, commodity, rate or a large
  company: macro data releases and their numbers; central-bank decisions, minutes, speeches with policy content;
  fiscal policy and budgets; tariffs, sanctions, wars and geopolitical events with economic impact; earnings
  results, guidance, profit warnings; M&A, IPOs of size, bankruptcies, defaults, large layoffs, major regulatory or
  legal actions against companies; rating changes of sovereigns/large issuers; commodity supply shocks (OPEC, outages);
  crypto market structure events (ETF flows/approvals, exchange failures, major hacks, regulation).
- `company` — company-specific news that is real reporting but smaller in market impact: product launches,
  partnerships, management changes, contracts, small-cap deals, analyst notes on one stock, local corporate news.
- `markets_analysis` — data-backed market coverage: market wraps ("stocks fall as yields rise"), sector or asset
  analysis with numbers, strategist views with specific data, technical analysis with levels, flows/positioning reports.
- `opinion_promo` — stock-picking and promotion rather than reporting: "should you buy", "3 stocks to buy", "better
  buy", "could make you a millionaire", listicles, personal-finance/service journalism (taxes, retirement accounts,
  credit cards, savings rates), sponsored content, paid-advice teasers, columns whose point is a recommendation,
  SEO price pages ("gold rate today in Delhi", "bitcoin price today").
- `offtopic` — not about markets or the economy: lifestyle, sports, celebrities, entertainment, culture, travel,
  health and science without an economic angle, local crime/accidents, local politics with no economic impact,
  human-interest features, weather without economic impact. A business feature with no market angle (a company's
  sponsorship of a sports team, a CEO's hobby) is `offtopic`.
- `auto_generated` — machine-written blurbs with no reporting: "X stock outperforms competitors on strong trading
  day", "shares rise 2% on Friday", automated price/volume summaries, automated earnings snippets without content,
  "BIST 100 günün ilk yarısında … puan" automatic summaries.

Tie-breaks: a market-moving event wins over company (e.g. a mega-cap's 10,000 job cuts = `market_moving`); a
data-backed market wrap = `markets_analysis`; a recommendation dressed as analysis = `opinion_promo`.

## sentiment (exactly one; market tone of the headline for the asset(s) it is about)
- `positive` — good for the asset/market in question (beats, upgrades, rate cuts welcomed, rallies, approvals).
- `negative` — bad (misses, downgrades, losses, sell-offs, bankruptcies, sanctions, war escalation).
- `neutral` — factual/schedule/no clear direction, mixed, or off-topic items.

## Output format
One JSON object per input line: `{"id": "<id>", "relevance": "<class>", "sentiment": "<label>"}` — same ids, same
order, nothing else.
