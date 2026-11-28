"""Substance, boilerplate detection, meta descriptions and lead summaries for news items.

The quality gate uses the pure helpers (:func:`substance_of`, :func:`clean_summary`,
:func:`is_boilerplate_summary`) to decide whether an item carries real content. The pipeline
uses :func:`fetch_meta_summary` to fill an empty summary from the article page, and
:func:`lead_summary` to build one from the body text.

Nothing here invents text: a summary is either taken from the publisher's own words or
absent (``None``). Parsers are pure; only :func:`fetch_meta_summary` touches the network.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Literal

from lxml import etree
from lxml import html as lxml_html

from awareness.markets.http import Fetcher, FetchResult
from awareness.markets.news.feeds import clean_text

log = logging.getLogger(__name__)

SUBSTANCE_BODY_WORDS = 120
SUBSTANCE_SUMMARY_CHARS = 120
META_MIN_CHARS = 60
LEAD_MAX_CHARS = 400

_MAX_PAGE_BYTES = 600_000
_MIN_CLEAN_CHARS = 25
_TITLE_TAIL_MAX_WORDS = 4
_TITLE_TAIL_MAX_CHARS = 40
_LEAD_MIN_WORDS = 4
_LEAD_MAX_SENTENCES = 3

# ---------------------------------------------------------------------------
# Boilerplate patterns
# ---------------------------------------------------------------------------

# WordPress-style feed footer: "The post <title> appeared first on <site>. Visit <site> ... like this."
_POST_TAIL_RE = re.compile(
    r"\bThe post\b.{0,400}?\bappeared first on\b[^.]{0,200}(?:\.[A-Za-z]{2,6})*\."
    r"(?:\s*Visit\b[^.]{0,200}\.)?",
    re.IGNORECASE | re.DOTALL,
)
# Feed artifact: a bare "Continued" glued in front of the footer. It is only a stub because of the footer.
_CONTINUED_BEFORE_FOOTER_RE = re.compile(r"\bContinued\s+(?=The post\b)", re.IGNORECASE)

# Trailing stubs; Turkish forms use explicit dotless-i / dotted-I classes so re.I cannot confuse them.
# "read more", "continue reading" and "continued" are only stubs when an ellipsis / [...] marker precedes them
# or when they are the whole string; a bare trailing word in a real sentence is content and must be kept.
_STUB_MARKER_RE = r"(?:\s*(?:\u2026|\.\.\.|\[\u2026\]|\[\.\.\.\]))"
_TRAILING_STUB_RE = re.compile(
    r"(?:^\s*(?:read\s+more|continue\s+reading)"
    rf"|{_STUB_MARKER_RE}\s*(?:read\s+more|continue\s+reading|continued)"
    rf"|(?:read\s+more|continue\s+reading|continued){_STUB_MARKER_RE}"
    rf"|(?:{_STUB_MARKER_RE})?\s*(?:click\s+here|subscribe\s+to\s+read"
    r"|devam[\u0131iI\u0130]?\s+i[\u00e7c\u00c7C]in\s+t[\u0131iI\u0130]klay[\u0131iI\u0130]n"
    r"|haberin\s+devam[\u0131iI\u0130]"
    r"|detaylar\s+haberimizde))\W*$",
    re.IGNORECASE,
)
_ELLIPSIS_TAIL_RE = re.compile(r"(?:\[\s*(?:\u2026|\.\.\.)\s*\]|\u2026|\.\.\.)\s*$")
# Site taglines that some feeds prepend to every summary (observed in the live store).
_FEED_TAGLINE_RE = re.compile(r"^InvestorPlace - Stock Market News, Stock Advice & Trading Tips\s*")
_URL_ONLY_RE = re.compile(r"^(?:\s*(?:https?://|www\.)\S+)+\s*$", re.IGNORECASE)
_WORD_RE = re.compile(r"[^\W_]+")
_WS_RE = re.compile(r"\s+")

# ---------------------------------------------------------------------------
# Lead-summary patterns
# ---------------------------------------------------------------------------

_ABBREV_RE = re.compile(
    r"\b(?:U\.S|U\.K|E\.U|U\.N|U\.A\.E|e\.g|i\.e|Ph\.D|vs|Inc|Corp|Co|Ltd|Plc|LLC|Dr|Mr|Mrs|Ms|Jr|Sr|St|No|Nos"
    r"|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec|Gen|Gov|Sen|Rep|Prof|Mt|Ave|approx|est|Fig|vol|pp)\."
    r"|(?<![A-Za-z])[A-Z]\."
)
_SENTENCE_SPLIT_RE = re.compile(r"(?:(?<=[.!?])|(?<=[.!?][\"'\u201d\u2019)]))\s+(?=[\"'\u201c\u2018(\[]?[A-Z0-9])")
_DATELINE_RE = re.compile(
    r"^(?:[A-Za-z0-9.,'\u2019 -]{1,60}\s*)?\((?:Reuters|AP|AFP|Bloomberg|CNBC|Xinhua|dpa|UPI|Associated Press"
    r"|Nikkei|Anadolu|IANS|PTI|ANI|TASS|Kyodo|Dow Jones|Bloomberg News)\)\s*[-\u2013\u2014:]+\s*"
)
_CAPS_DATELINE_RE = re.compile(r"^[A-Z][A-Z .,'\u2019-]{2,60}\s*\([A-Z][a-z][A-Za-z .&-]{1,30}\)\s*[-\u2013\u2014]+\s*")
_BOILER_SENTENCE_RE = re.compile(
    r"^(?:photo|photograph|image|picture|pictured|credit|image source|photo credit|photo by|source)\s*[:/]"
    r"|^(?:sign up for|subscribe (?:to|for)|advertisement\b|read more|continue reading|click here|related:"
    r"|also read|read also|follow us)"
    r"|^(?:By|Written by|Reporting by|Edited by)\s+(?-i:[A-Z])[^\s]*(?:\s+(?-i:[A-Z])[^\s]*){0,4}\s*\.?$"
    r"|©|all rights reserved"
    r"|\bcookies?\b.*\b(?:accept|consent|settings)\b|\b(?:accept|consent)\b.*\bcookies?\b",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Meta description patterns
# ---------------------------------------------------------------------------

_GENERIC_SITE_PHRASES = ("latest news", "breaking news", "official site", "stock quotes")
_STOPWORDS = frozenset(
    "with from that this they their have will your about after over into more than what when which says said "
    "were been also news stock quotes".split()
)
_META_PRIORITY = {"og:description": 0, "twitter:description": 1, "description": 2}


def _tokens(text: str) -> list[str]:
    return _WORD_RE.findall(text.casefold())


def _norm(text: str) -> str:
    """Case- and punctuation-insensitive form: word tokens joined by single spaces."""
    return " ".join(_tokens(text))


def _content_words(text: str) -> set[str]:
    return {word for word in _tokens(text) if len(word) >= 4 and word not in _STOPWORDS}


def _strip_noise(text: str) -> str:
    """Remove feed footers and trailing stubs, collapse whitespace. May return ``""``."""
    value = _POST_TAIL_RE.sub(" ", _CONTINUED_BEFORE_FOOTER_RE.sub("", text))
    value = _FEED_TAGLINE_RE.sub("", _WS_RE.sub(" ", value).strip())
    while True:
        previous = value
        value = _TRAILING_STUB_RE.sub("", value).rstrip(" -|\u2013\u2014:,;")
        value = _ELLIPSIS_TAIL_RE.sub("", value).rstrip()
        if value == previous:
            break
    return value.strip()


def _is_boilerplate_core(core: str, title: str) -> bool:
    """Judge an already-stripped summary against the article title."""
    if not core or len(core) < _MIN_CLEAN_CHARS or _URL_ONLY_RE.match(core):
        return True
    norm_core = _norm(core)
    if not norm_core:
        return True
    norm_title = _norm(title)
    return bool(norm_title) and _echoes_title(norm_core, norm_title)


def _echoes_title(norm_core: str, norm_title: str) -> bool:
    """True when the summary is the title (or a prefix of it), or the title plus a short publisher name."""
    if norm_title.startswith(norm_core):
        return True
    if not norm_core.startswith(norm_title):
        return False
    tail = norm_core[len(norm_title) :].strip()
    # Google-News style "<title>  <publisher>": a short publisher name after the title.
    return not tail or (len(tail.split()) <= _TITLE_TAIL_MAX_WORDS and len(tail) <= _TITLE_TAIL_MAX_CHARS)


def clean_summary(summary: str | None, title: str) -> str | None:
    """Summary text with markup, feed footers and stubs removed; ``None`` when nothing meaningful is left."""
    if summary is None:
        return None
    text = clean_text(summary)
    if not text:
        return None
    core = _strip_noise(text)
    if _is_boilerplate_core(core, title):
        return None
    return core


def is_boilerplate_summary(summary: str | None, title: str) -> bool:
    """True when the summary carries no information beyond the title or the feed's own footer."""
    return clean_summary(summary, title) is None


def substance_of(title: str, summary: str | None, body_text: str | None) -> Literal["full", "summary", "headline"]:
    """How much an item says: the full body, a real summary, or only its headline."""
    if body_text and len(body_text.split()) >= SUBSTANCE_BODY_WORDS:
        return "full"
    cleaned = clean_summary(summary, title)
    if cleaned is not None and len(cleaned) >= SUBSTANCE_SUMMARY_CHARS:
        return "summary"
    return "headline"


# ---------------------------------------------------------------------------
# Lead summary
# ---------------------------------------------------------------------------


def _split_sentences(text: str) -> list[str]:
    """Sentence split that keeps abbreviations (U.S., Inc., Dr., single initials) and decimals (2.5%) intact."""
    protected = _ABBREV_RE.sub(lambda match: match.group(0).replace(".", "\x00"), text)
    parts = _SENTENCE_SPLIT_RE.split(protected)
    sentences = [part.replace("\x00", ".").strip() for part in parts]
    return [sentence for sentence in sentences if sentence]


def _strip_dateline(sentence: str) -> str:
    for pattern in (_DATELINE_RE, _CAPS_DATELINE_RE):
        match = pattern.match(sentence)
        if match:
            return sentence[match.end() :].strip()
    return sentence


def _is_lead_noise(sentence: str, title: str) -> bool:
    if len(sentence.split()) < _LEAD_MIN_WORDS:
        return True
    if _norm(sentence) == _norm(title):
        return True
    if _BOILER_SENTENCE_RE.search(sentence):
        return True
    return is_boilerplate_summary(sentence, title)


def lead_summary(body_text: str, title: str, *, max_chars: int = LEAD_MAX_CHARS) -> str | None:
    """Two or three opening sentences of the body, minus bylines, photo credits, datelines and promos.

    Only whole sentences are returned, and the result never exceeds ``max_chars``. ``None`` when the
    body yields fewer than :data:`META_MIN_CHARS` characters.
    """
    if not body_text:
        return None
    body = clean_text(body_text)
    if not body:
        return None
    kept: list[str] = []
    for sentence in _split_sentences(body):
        candidate = _strip_dateline(sentence)
        if _is_lead_noise(candidate, title):
            continue
        kept.append(candidate)
        if len(kept) == _LEAD_MAX_SENTENCES:
            break
    if not kept:
        return None
    joined = ""
    for sentence in kept:
        candidate = f"{joined} {sentence}".strip()
        if len(candidate) > max_chars:
            break
        joined = candidate
    if len(joined) < META_MIN_CHARS:
        return None
    return joined


# ---------------------------------------------------------------------------
# Meta description
# ---------------------------------------------------------------------------


def _is_generic_site_description(description: str, title: str) -> bool:
    lowered = description.casefold()
    if not any(phrase in lowered for phrase in _GENERIC_SITE_PHRASES):
        return False
    return len(_content_words(description) & _content_words(title)) < 2


def _meta_candidates(root: Any) -> list[str]:
    ranked: list[tuple[int, int, str]] = []
    for position, meta in enumerate(root.iter("meta")):
        content = meta.get("content")
        if not content:
            continue
        keys = {(meta.get(attr) or "").strip().lower() for attr in ("property", "name", "itemprop")}
        priorities = [_META_PRIORITY[key] for key in keys if key in _META_PRIORITY]
        if priorities:
            ranked.append((min(priorities), position, content))
    ranked.sort()
    return [content for _, _, content in ranked]


def meta_description(html: str, *, title: str) -> str | None:
    """Publisher's own description from og:description, twitter:description or meta description.

    Rejected when boilerplate, shorter than :data:`META_MIN_CHARS`, equal to the title, or a generic site
    tagline unrelated to the title. ``None`` when no candidate survives.
    """
    if not html or not html.strip():
        return None
    try:
        root = lxml_html.fromstring(html)
    except (ValueError, etree.LxmlError):
        return None
    for raw in _meta_candidates(root):
        text = _WS_RE.sub(" ", clean_text(raw) or "").strip()
        if not text or _is_generic_site_description(text, title):
            continue
        cleaned = clean_summary(text, title)
        if cleaned is None or len(cleaned) < META_MIN_CHARS:
            continue
        if _norm(cleaned) == _norm(title):
            continue
        return cleaned
    return None


def _decode(content: bytes, content_type: str) -> str:
    charset = "utf-8"
    lowered = content_type.lower()
    if "charset=" in lowered:
        charset = lowered.split("charset=", 1)[1].split(";")[0].strip().strip("\"'") or "utf-8"
    try:
        text = content.decode(charset, errors="replace")
    except LookupError:
        text = content.decode("utf-8", errors="replace")
    return text.removeprefix("﻿")


async def fetch_meta_summary(
    fetcher: Fetcher,
    url: str,
    *,
    title: str,
    robots: Any | None = None,
    user_agent: str,
) -> str | None:
    """Fetch the article page with the honest bot profile and return its meta description, or ``None``.

    Respects robots.txt when ``robots`` is given. Only HTML responses are read, at most the first 600 KB.
    Never raises: refusals, cooldowns, network and decode failures all give ``None``.
    """
    try:
        if robots is not None and not await robots.allowed(fetcher, url, user_agent):
            return None
        result = await fetcher.get(
            url,
            profile="bot",
            guard_scope="article",
            timeout=12,
            max_retries=1,
            max_bytes=_MAX_PAGE_BYTES,
        )
        return _meta_from_result(result, title=title)
    except Exception as exc:  # refusals, cooldowns, network and decode failures all mean "no summary"
        log.debug("meta fetch failed for %s: %s", url, exc)
        return None


def _meta_from_result(result: FetchResult, *, title: str) -> str | None:
    """Meta description from an HTML response; ``None`` for errors and non-HTML content."""
    if result.status >= 400:
        return None
    content_type = next(
        (str(value) for key, value in (result.headers or {}).items() if str(key).lower() == "content-type"),
        "",
    )
    lowered = content_type.lower()
    if "text/html" not in lowered and "application/xhtml" not in lowered:
        return None
    page = _decode(bytes(result.content[:_MAX_PAGE_BYTES]), content_type)
    return meta_description(page, title=title)


__all__ = [
    "LEAD_MAX_CHARS",
    "META_MIN_CHARS",
    "SUBSTANCE_BODY_WORDS",
    "SUBSTANCE_SUMMARY_CHARS",
    "clean_summary",
    "fetch_meta_summary",
    "is_boilerplate_summary",
    "lead_summary",
    "meta_description",
    "substance_of",
]
