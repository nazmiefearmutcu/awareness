# T03 — Substance, boilerplate detection, meta and lead summaries

Spec §4.1 (substance contract) and §4.2 (2, 3). The quality gate v2 uses these pure helpers to decide whether an
item has real substance; the pipeline uses the async fetch to fill empty summaries.

## Files
- Create `src/awareness/markets/news/enrich.py`
- Create `tests/markets/v2/test_enrich.py` and fixtures under `tests/markets/fixtures/v2/enrich/`

## API (binding)
```python
SUBSTANCE_BODY_WORDS = 120
SUBSTANCE_SUMMARY_CHARS = 120
META_MIN_CHARS = 60
LEAD_MAX_CHARS = 400
def is_boilerplate_summary(summary: str | None, title: str) -> bool
    # True for None/empty, == title (case/punctuation-insensitive), title-prefix-only, < 25 chars after cleanup,
    # "Read more", "Continue reading", "Click here", "The post … appeared first on …" only, "Subscribe to read",
    # "[…]" stubs, URLs only, Google-News style "<title>  <publisher>" summaries (title followed by a publisher name),
    # Turkish equivalents ("Devamı için tıklayın", "Haberin devamı", "Detaylar haberimizde").
def clean_summary(summary: str | None, title: str) -> str | None
    # strips HTML remnants, "The post … appeared first on …" tails, trailing "Read more…", repeated whitespace;
    # returns None when what is left is boilerplate.
def substance_of(title: str, summary: str | None, body_text: str | None) -> Literal["full", "summary", "headline"]
    # full: body word count >= SUBSTANCE_BODY_WORDS; summary: clean summary >= SUBSTANCE_SUMMARY_CHARS;
    # else headline.
def lead_summary(body_text: str, title: str, *, max_chars: int = LEAD_MAX_CHARS) -> str | None
    # first 2-3 sentences of the body that are not boilerplate (bylines, "Photo:", "Image source:", datelines
    # like "NEW YORK (Reuters) -" are stripped but the sentence after them kept, "Sign up for…", cookie/consent
    # notices, "Advertisement"), joined, cut at a sentence end <= max_chars; None if < META_MIN_CHARS.
    # Sentence split must handle abbreviations (U.S., Inc., Corp., Dr., No., e.g., vs.) and decimals (2.5%).
def meta_description(html: str, *, title: str) -> str | None
    # og:description, then twitter:description, then meta name=description; HTML-unescaped, whitespace-normalised;
    # rejected when boilerplate per is_boilerplate_summary or shorter than META_MIN_CHARS or equal to the title or a
    # generic site description (heuristic: contains the site's tagline words like "latest news", "breaking news",
    # "official site", "stock quotes" AND no overlap >= 2 content words with the title).
async def fetch_meta_summary(fetcher: Fetcher, url: str, *, title: str, robots: Any | None = None,
                             user_agent: str) -> str | None
    # GET the article page with fetcher.get(url, profile="bot", guard_scope="article", timeout=12, max_retries=1);
    # respects robots via robots.allowed(fetcher, url, user_agent) when robots is given (see
    # awareness.markets.news.extract.RobotsChecker); only text/html responses; reads at most the first 600 KB;
    # returns meta_description(...) or None. Never raises (FetchError, HostCoolingDown, decode errors -> None).
```
- Use `lxml.html` for parsing (tolerant), not regex-only.

## Fixtures (capture real pages once, honest client = settings.bot_user_agent)
Use these URLs (from the live store; if one 404s pick another recent URL of the same publisher from the DB
read-only): a Bloomberg article, an FT article, an investing.com news article, a CoinDesk article, a Nikkei Asia
article, a Globe and Mail article, a CNBC article. Save each page trimmed to its `<head>` plus the first 30 KB of
`<body>`. Record in the report which publishers returned a usable meta description and which refused (status).
Also save 2 real feed items with boilerplate summaries (take from the DB read-only: summaries containing
"appeared first on" or equal to the title).

## Tests
Every helper on real fixtures and on targeted edge strings (EN + TR); `fetch_meta_summary` with a fake fetcher:
html success, non-html content-type, FetchError, HostCoolingDown, robots disallow.

## Live smoke (required)
For 20 recent DB items with empty summary (read-only query, publishers among investing_com, seeking_alpha,
coindesk, reuters, barrons, nikkei, bloomberg), run `fetch_meta_summary` and report how many got a usable
summary per publisher, and 3 examples.
