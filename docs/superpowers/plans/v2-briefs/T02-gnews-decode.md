# T02 — Google News redirect decoding

Spec §4.2 (1). 5.5 % of stored item URLs are `https://news.google.com/rss/articles/<id>?oc=5` redirects that hide the
publisher link. Decode them to the publisher URL.

## Files
- Create `src/awareness/markets/news/gnews_decode.py`
- Create `tests/markets/v2/test_gnews_decode.py` and fixtures under `tests/markets/fixtures/v2/gnews/`

## Mechanism (verified live 2026-11-29 with plain httpx, bot-style request, no special headers)
1. `GET https://news.google.com/rss/articles/<id>` → HTML containing a `c-wiz` element with attributes
   `data-n-a-sg="<signature>"` and `data-n-a-ts="<unix timestamp>"`.
2. `POST https://news.google.com/_/DotsSplashUi/data/batchexecute` with form field
   `f.req = json.dumps([[["Fbv4je", json.dumps(INNER), None, "generic"]]])` where
   `INNER = ["garturlreq", [["X","X",["X","X"],None,None,1,1,"US:en",None,1,None,None,None,None,None,0,1],"X","X",1,[1,1,1],1,1,None,0,0,None,0], <id>, <ts:int>, "<sig>"]`
   and header `Content-Type: application/x-www-form-urlencoded;charset=UTF-8`.
   The response body has a `)]}'` prefix line; after splitting on the first blank line (`"\n\n"`), `json.loads` the rest:
   `arr[0][2]` is a JSON string whose element `[1]` is the publisher URL.
This is exactly what the page does when a reader opens it; no identity spoofing is involved. Use the Fetcher's
`get` and `post` paths? The Fetcher has `get` and `post_json` only; add NO new Fetcher method — instead accept a
small `poster` callable in the decoder (see API) so the collector side can pass an httpx-based form POST that uses
the same honest UA. Keep the module self-contained.

## API
```python
GNEWS_PREFIX = "https://news.google.com/rss/articles/"
def is_gnews_redirect(url: str) -> bool        # also accepts news.google.com/articles/<id> and /read/<id>
def article_id(url: str) -> str | None
def parse_signature(html: str) -> tuple[str, int] | None          # (sig, ts) or None
def build_batchexecute_form(article_id: str, sig: str, ts: int) -> dict[str, str]
def parse_batchexecute_response(text: str) -> str | None          # publisher URL or None (validate http(s) and not news.google.com)
class GoogleNewsDecoder:
    def __init__(self, *, user_agent: str, kv: Any | None = None, min_interval_s: float = 1.0,
                 client: httpx.AsyncClient | None = None, timeout_s: float = 15.0) -> None
    async def decode(self, url: str) -> str | None                 # cached in kv under "gnews.decoded:<id>" (value: url or "" for a
                                                                  # permanent failure); never raises — returns None on any error
    async def decode_many(self, urls: list[str], *, limit: int = 40) -> dict[str, str]   # sequential, paced; only redirects
    async def aclose(self) -> None
```
- Pacing: at most one decode (2 requests) per `min_interval_s`; stop early (return what you have) after 3
  consecutive failures in one `decode_many` call, and set kv `gnews.decoder_paused_until` (30 min) so later calls
  return `{}` until then. A 429 or 403 pauses for 6 h.
- Use the honest UA passed in (the service passes `settings.bot_user_agent`); `follow_redirects=True`.

## Fixtures
Capture once (honest client): the article HTML for 2 real redirect URLs (take them read-only from
`C:/Users/Kullanıcı/awareness/data/markets/markets.sqlite`, `SELECT url FROM news WHERE url LIKE 'https://news.google.com/rss/articles/%' ORDER BY published_at DESC LIMIT 2`, open with
`sqlite3.connect("file:...?mode=ro", uri=True)`) and their batchexecute responses. Trim the HTML to the part
containing the `c-wiz` attributes plus surrounding 2 KB if it is large.

## Tests
parse_signature on the fixture; form building exact structure; response parsing (fixture) → expected publisher URL;
garbage / empty / error responses → None; `decode` with a fake client (no network): cache hit path, failure caching,
pause after 3 failures, 429 pause.

## Live smoke (required)
Decode 10 recent redirect URLs from the DB with the real decoder; report success count and 3 example mappings.
