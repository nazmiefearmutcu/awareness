# T04 — Syndication origin and auto-generated content detection

Spec §4.3. Motley Fool, Zacks and similar promo/contributor content is syndicated onto hosts we rank higher (The
Globe and Mail, Yahoo Finance, MarketWatch, Nasdaq.com, Business Insider markets). Auto-generated price blurbs
(MarketWatch "Broadcom Inc. stock outperforms competitors on strong trading day") carry no reporting. Both must be
detected so the quality gate can cap them at `low`.

## Files
- Create `src/awareness/markets/news/origin.py`
- Create `src/awareness/markets/data/origin_rules.yaml`
- Create `tests/markets/v2/test_origin.py` (+ a small JSON fixture of real examples under
  `tests/markets/fixtures/v2/origin/examples.json`)

## API (binding)
```python
@dataclass(frozen=True)
class OriginVerdict:
    origin: str | None            # syndicated origin id, e.g. "motley_fool", "zacks", "simply_wall_st"; None when native
    auto_generated: bool
    reasons: list[str]            # e.g. ["syndicated:motley_fool(author)", "auto_generated:mw_outperforms"]
class OriginDetector:
    def __init__(self, rules_path: Path | None = None) -> None
    def detect(self, *, title: str, url: str, author: str | None, summary: str | None,
               body_text: str | None, publisher_id: str | None) -> OriginVerdict
def default_detector() -> OriginDetector       # lru_cache'd, loads data/origin_rules.yaml
```

## Rules (data/origin_rules.yaml; regexes case-insensitive)
- Origins: motley_fool (author contains "Motley Fool", body/summary "The Motley Fool has positions in",
  "fool.com" URLs, title patterns typical of Fool: "^\d+ (Stocks?|Reasons)", "Just Bought", "Better Buy",
  "Could Turn \$", "Millionaire-Maker"), zacks ("Zacks Equity Research", "Zacks Investment Research", "Zacks Rank",
  "zacks.com"), simply_wall_st, investorplace, benzinga (only when syndicated on another host), marketbeat
  ("MarketBeat"), gurufocus, 24_7_wall_st ("24/7 Wall St."), kiplinger, tipranks, investorsobserver,
  insidermonkey, seeking_alpha (when carried on another host). A rule matches on author, URL path/host, the
  syndication footer in summary/body, or a title pattern; title patterns alone count only when the host is a known
  syndication carrier (globe_and_mail, yahoo_finance, marketwatch, nasdaq, business_insider, msn, forbes contributor
  paths `/sites/`).
- Auto-generated (`auto_generated: true`): MarketWatch automated stock moves ("stock (outperforms|underperforms)
  (competitors|market) on (strong|weak|.*) trading day", "shares (rise|fall|climb|drop) .* (on|in) .* trading
  (day|session)" with no body), "stock price today", "price prediction", "(rises|falls) [0-9.]+% (to|at) \$",
  "Stock Market Today:" live-blog shells without body, earnings blurbs of the form "<Company> (TICKER) Q[1-4]
  (EPS|Earnings) .* (Beat|Miss|Top|Lag)" when body is empty and the host is a carrier, and Turkish automated
  "Borsa İstanbul'da günün ilk yarısında" / "BIST 100 endeksi günü .* puan" ticker summaries without body.
- Native publisher pieces must NOT be flagged: a Reuters/AP/CNBC/Bloomberg story ABOUT Motley Fool is native.

## Fixture
Build `examples.json` from REAL stored items (read-only query of
`C:/Users/Kullanıcı/awareness/data/markets/markets.sqlite`, `sqlite3.connect("file:...?mode=ro", uri=True)`, table
`news`, JSON column `doc` has title/url/author/summary/publisher_id): at least 40 positives (syndicated or
auto-generated, from globe_and_mail, marketwatch, business_insider, yahoo/nasdaq if present) and 40 negatives
(native CNBC, Bloomberg, Reuters, FT, Anadolu, Dünya…). Label them by hand in the JSON (`"expected_origin"`,
`"expected_auto"`). Do not include body_text (keep the file small); include summary.

## Tests
Precision/recall on examples.json: every expected positive detected with the right origin; zero false positives
on the negatives. Targeted unit tests per rule family.

## Report
Counts over the last 30 days of the store (read-only): how many items per publisher would be flagged syndicated /
auto-generated.
