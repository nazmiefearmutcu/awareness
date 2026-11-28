"""v2 news enrichment: boilerplate detection, substance, lead summaries, meta descriptions, fetch."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from awareness.markets.http import FetchError, FetchResult, HostCoolingDown
from awareness.markets.news.enrich import (
    LEAD_MAX_CHARS,
    META_MIN_CHARS,
    SUBSTANCE_BODY_WORDS,
    SUBSTANCE_SUMMARY_CHARS,
    clean_summary,
    fetch_meta_summary,
    is_boilerplate_summary,
    lead_summary,
    meta_description,
    substance_of,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "v2" / "enrich"
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
UA = "AwarenessMarkets-test/1.0"
TITLE = "BlackRock Shifts AI Bets, Adds Equity Risk in New Model Shakeup"


def _page(name: str) -> str:
    return (FIXTURES / f"{name}.html").read_text(encoding="utf-8")


def _feed_items() -> list[dict[str, Any]]:
    return json.loads((FIXTURES / "feed_items.json").read_text(encoding="utf-8"))["items"]


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeFetcher:
    def __init__(self, result: FetchResult | None = None, exc: BaseException | None = None) -> None:
        self.result = result
        self.exc = exc
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def get(self, url: str, **kwargs: Any) -> FetchResult:
        self.calls.append((url, kwargs))
        if self.exc is not None:
            raise self.exc
        assert self.result is not None
        return self.result


class FakeRobots:
    def __init__(self, allow: bool) -> None:
        self.allow = allow
        self.asked: list[str] = []

    async def allowed(self, fetcher: Any, url: str, user_agent: str) -> bool:
        self.asked.append(user_agent)
        return self.allow


def _result(body: bytes | str, *, ctype: str = "text/html; charset=utf-8", status: int = 200) -> FetchResult:
    content = body.encode("utf-8") if isinstance(body, str) else body
    return FetchResult(
        url="https://example.com/a",
        status=status,
        content=content,
        headers={"content-type": ctype},
        fetched_at=NOW,
    )


def _html(meta: str, body: str = "<p>Body</p>") -> str:
    return f"<html><head><title>x</title>{meta}</head><body>{body}</body></html>"


# ---------------------------------------------------------------------------
# Boilerplate and cleaning
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "summary",
    [
        None,
        "",
        "   \n ",
        "BlackRock Shifts AI Bets, Adds Equity Risk in New Model Shakeup.",  # equal to title
        "BlackRock Shifts AI Bets, Adds Equity Risk",  # title prefix only
        "Too short.",
        "Read more",
        "Continue reading",
        "Click here",
        "Subscribe to read",
        "[…]",
        "https://example.com/a https://example.com/b",
        "The post BlackRock Shifts AI Bets appeared first on Benzinga. Visit Benzinga to get more great content like this.",
        "BlackRock Shifts AI Bets, Adds Equity Risk in New Model Shakeup  Bloomberg.com",  # Google News style
        "Devamı için tıklayın",
        "Haberin devamı",
        "Detaylar haberimizde",
    ],
)
def test_boilerplate_summaries_are_detected(summary: str | None) -> None:
    assert is_boilerplate_summary(summary, TITLE) is True
    assert clean_summary(summary, TITLE) is None


def test_real_article_sentence_is_not_boilerplate() -> None:
    summary = "The asset manager is reshuffling its artificial intelligence exposure after a selloff in stocks."
    assert is_boilerplate_summary(summary, TITLE) is False
    assert clean_summary(summary, TITLE) == summary


def test_turkish_real_sentence_is_kept() -> None:
    summary = "Merkez Bankası faiz kararını açıkladı ve enflasyon beklentilerini yukarı yönlü revize etti."
    assert is_boilerplate_summary(summary, "Merkez Bankası faiz kararı") is False


def test_clean_summary_strips_html_and_whitespace() -> None:
    summary = "<p>Shares   of  the <b>fund</b> rose&nbsp;sharply after the earnings report was released.</p>"
    assert (
        clean_summary(summary, "Other headline")
        == "Shares of the fund rose sharply after the earnings report was released."
    )


def test_clean_summary_removes_feed_footer_and_keeps_body() -> None:
    summary = (
        "The post Best Energy Stocks by Ryan Peterson appeared first on Benzinga. Visit Benzinga to get more "
        "great content like this. The energy stocks sector is made up of companies involved in production and "
        "refining of fuels. Continued The post Best Energy Stocks by Ryan Peterson appeared first on Benzinga. "
        "Visit Benzinga to get more great content like this."
    )
    cleaned = clean_summary(summary, "Best Energy Stocks")
    assert cleaned is not None
    assert cleaned.startswith("The energy stocks sector is made up of companies")
    assert "appeared first" not in cleaned
    assert "Continued" not in cleaned


def test_clean_summary_removes_trailing_read_more_after_real_text() -> None:
    summary = "The central bank kept rates steady and signalled that cuts remain possible next year. Read more…"
    assert clean_summary(summary, "Central bank holds") == (
        "The central bank kept rates steady and signalled that cuts remain possible next year."
    )


def test_clean_summary_removes_turkish_trailing_stub() -> None:
    summary = "Borsa İstanbul günü yükselişle tamamladı ve bankacılık endeksi öne çıktı. Devamı için tıklayın"
    cleaned = clean_summary(summary, "Borsa günü yükselişle bitirdi")
    assert cleaned == "Borsa İstanbul günü yükselişle tamamladı ve bankacılık endeksi öne çıktı."


@pytest.mark.parametrize(
    "summary",
    [
        "Stocks rose as the dollar eased and bond yields continued",
        "The rally in regional bank shares has continued.",
        "Analysts said the new capital rules leave investors wanting to read more.",
        "Shoppers kept spending through the holidays, and the retail rebound has continued",
        "The company said it will continue reading the filings before deciding on the bid.",
    ],
)
def test_real_sentences_ending_in_continued_or_read_more_are_kept(summary: str) -> None:
    assert clean_summary(summary, TITLE) == summary


@pytest.mark.parametrize(
    ("summary", "expected"),
    [
        ("Central bank kept rates on hold and flagged cuts next year… continued", "Central bank kept rates on hold and flagged cuts next year"),
        ("Central bank kept rates on hold and flagged cuts next year [...] continue reading", "Central bank kept rates on hold and flagged cuts next year"),
        ("Central bank kept rates on hold and flagged cuts next year ... Read more", "Central bank kept rates on hold and flagged cuts next year"),
    ],
)
def test_marker_gated_stubs_are_still_removed(summary: str, expected: str) -> None:
    assert clean_summary(summary, "Central bank holds") == expected


@pytest.mark.parametrize("item", _feed_items(), ids=lambda item: item["publisher_id"])
def test_real_feed_boilerplate_items(item: dict[str, Any]) -> None:
    cleaned = clean_summary(item["summary"], item["title"])
    assert cleaned is not None
    assert "appeared first on" not in cleaned
    assert "Visit " not in cleaned or "get more great content" not in cleaned
    assert len(cleaned) >= SUBSTANCE_SUMMARY_CHARS
    assert substance_of(item["title"], item["summary"], None) == "summary"


def test_real_feed_investorplace_tagline_removed() -> None:
    item = next(i for i in _feed_items() if i["publisher_id"] == "investorplace")
    cleaned = clean_summary(item["summary"], item["title"])
    assert cleaned is not None
    assert cleaned.startswith("Since peaking in July")


# ---------------------------------------------------------------------------
# Substance
# ---------------------------------------------------------------------------


def test_substance_full_needs_body_words() -> None:
    body = " ".join(["word"] * SUBSTANCE_BODY_WORDS)
    assert substance_of("T", None, body) == "full"
    assert substance_of("T", None, " ".join(["word"] * (SUBSTANCE_BODY_WORDS - 1))) == "headline"


def test_substance_summary_needs_clean_length() -> None:
    long_summary = "x" * SUBSTANCE_SUMMARY_CHARS
    assert substance_of("Headline", long_summary, None) == "summary"
    assert substance_of("Headline", "x" * (SUBSTANCE_SUMMARY_CHARS - 1), None) == "headline"


def test_substance_boilerplate_summary_counts_as_headline() -> None:
    assert substance_of("Read this", "Read more", None) == "headline"
    assert substance_of("Title", None, None) == "headline"


# ---------------------------------------------------------------------------
# Lead summary
# ---------------------------------------------------------------------------


def test_lead_summary_strips_dateline_photo_promo_and_keeps_abbreviations() -> None:
    body = (
        "NEW YORK (Reuters) - The U.S. economy grew 2.5% in the third quarter, beating forecasts. "
        "Photo: Getty Images. "
        "Sign up for our daily newsletter to get the top stories. "
        "Dr. Smith of Acme Inc. said the outlook for Corp. earnings remains strong into next year. "
        "A fourth sentence that should not appear in the lead."
    )
    lead = lead_summary(body, "Economy grows", max_chars=LEAD_MAX_CHARS)
    assert lead == (
        "The U.S. economy grew 2.5% in the third quarter, beating forecasts. "
        "Dr. Smith of Acme Inc. said the outlook for Corp. earnings remains strong into next year. "
        "A fourth sentence that should not appear in the lead."
    )
    assert "Photo" not in lead
    assert "newsletter" not in lead
    assert "NEW YORK" not in lead


def test_lead_summary_removes_byline_and_cookie_notice() -> None:
    body = (
        "By Jane Roe. "
        "We use cookies to improve your experience; accept or manage consent settings. "
        "Oil prices climbed on Tuesday after OPEC signalled a deeper cut to output this winter. "
        "Traders said the move would tighten the market into the new year."
    )
    lead = lead_summary(body, "Oil climbs")
    assert lead is not None
    assert lead.startswith("Oil prices climbed on Tuesday")
    assert "cookies" not in lead
    assert "Jane Roe" not in lead


def test_lead_summary_respects_max_chars_on_sentence_boundary() -> None:
    first = "The index rose modestly as tech shares recovered from an early selloff this morning."
    second = "Analysts said the gains were fragile given thin volume across the global markets today."
    lead = lead_summary(f"{first} {second}", "Index rises", max_chars=len(first) + 5)
    assert lead == first


def test_lead_summary_none_when_too_short_or_empty() -> None:
    assert lead_summary("", "T") is None
    assert lead_summary("Short one.", "T") is None
    assert lead_summary("Photo: Reuters. Advertisement. Read more", "T") is None


def test_lead_summary_none_when_first_sentence_exceeds_max() -> None:
    body = "The company " + "reported " * 60 + "results."
    assert lead_summary(body, "Results", max_chars=100) is None


def test_lead_summary_drops_title_sentence() -> None:
    body = (
        "Economy grows faster than expected. "
        "The labour market also improved notably over the quarter, with hiring broad across sectors."
    )
    lead = lead_summary(body, "Economy grows faster than expected")
    assert lead == "The labour market also improved notably over the quarter, with hiring broad across sectors."


# ---------------------------------------------------------------------------
# Meta descriptions
# ---------------------------------------------------------------------------


def test_meta_real_bloomberg_page() -> None:
    desc = meta_description(_page("bloomberg"), title=TITLE)
    assert desc is not None
    assert desc.startswith("BlackRock Inc. is reshuffling its artificial intelligence exposure")
    assert len(desc) >= META_MIN_CHARS


def test_meta_real_cnbc_page_unescapes_entities() -> None:
    desc = meta_description(_page("cnbc"), title="U.S. denies Iran claims over USS Abraham Lincoln strike")
    assert (
        desc
        == "Centcom denied a claim by the head of Iran's navy that his country's forces struck the USS Abraham Lincoln aircraft carrier on the first day of the war."
    )


def test_meta_real_nikkei_page_prefers_og_description() -> None:
    desc = meta_description(_page("nikkei"), title="US toy sellers pin tariff hopes on third Trump-Xi meeting")
    assert desc == "China duties squeeze importers as holiday shopping season begins"


def test_meta_real_globe_page_rejects_short_description() -> None:
    assert meta_description(_page("globe_and_mail"), title="TC Energy outlines NGTL pipeline expansion plan") is None


def test_meta_priority_og_then_twitter_then_name() -> None:
    long_text = "A detailed description of the article that is comfortably longer than sixty characters in total."
    other = "Another detailed description that is also comfortably longer than sixty characters in total here."
    html = _html(
        f'<meta name="description" content="{other}"/><meta name="twitter:description" content="{long_text}"/>'
    )
    assert meta_description(html, title="Article headline") == long_text
    html = _html(f'<meta name="description" content="{other}"/>')
    assert meta_description(html, title="Article headline") == other


def test_meta_rejects_equal_title_boilerplate_and_generic_site_tagline() -> None:
    title = "Gold prices rise on safe-haven demand"
    same = _html(f'<meta property="og:description" content="{title}"/>')
    assert meta_description(same, title=title) is None
    feed = _html(
        '<meta property="og:description" content="The post Gold prices rise appeared first on Example. '
        'Visit Example to get more great content like this and more here today."/>'
    )
    assert meta_description(feed, title=title) is None
    generic = _html(
        '<meta name="description" content="Latest news, breaking news and stock quotes from the official site."/>'
    )
    assert meta_description(generic, title=title) is None


def test_meta_generic_tagline_kept_when_it_overlaps_title() -> None:
    title = "Breaking news on gold prices and safe haven stock demand"
    desc = "Breaking news on gold prices and stock demand as safe haven buying returns to the market."
    html = _html(f'<meta property="og:description" content="{desc}"/>')
    assert meta_description(html, title=title) == desc


def test_meta_empty_or_malformed_html() -> None:
    assert meta_description("", title="T") is None
    assert meta_description("<html><head>", title="T") is None


# ---------------------------------------------------------------------------
# fetch_meta_summary
# ---------------------------------------------------------------------------

_GOOD_META = (
    '<meta property="og:description" content="Regulators on Tuesday proposed new rules for stablecoin '
    'reserves, a move that would reshape how issuers hold short-term government debt."/>'
)


@pytest.mark.asyncio
async def test_fetch_meta_summary_success_and_call_options() -> None:
    fetcher = FakeFetcher(_result(_html(_GOOD_META)))
    summary = await fetch_meta_summary(fetcher, "https://example.com/a", title="Stablecoin rules", user_agent=UA)
    assert summary is not None
    assert summary.startswith("Regulators on Tuesday proposed new rules")
    url, kwargs = fetcher.calls[0]
    assert url == "https://example.com/a"
    assert kwargs == {
        "profile": "bot",
        "guard_scope": "article",
        "timeout": 12,
        "max_retries": 1,
        "max_bytes": 600_000,
    }


@pytest.mark.asyncio
async def test_fetch_meta_summary_non_html_is_ignored() -> None:
    fetcher = FakeFetcher(_result(_html(_GOOD_META), ctype="application/pdf"))
    assert await fetch_meta_summary(fetcher, "https://example.com/a", title="T", user_agent=UA) is None


@pytest.mark.asyncio
async def test_fetch_meta_summary_http_error_status_is_ignored() -> None:
    fetcher = FakeFetcher(_result(_html(_GOOD_META), status=404))
    assert await fetch_meta_summary(fetcher, "https://example.com/a", title="T", user_agent=UA) is None


@pytest.mark.asyncio
async def test_fetch_meta_summary_fetch_error_returns_none() -> None:
    fetcher = FakeFetcher(exc=FetchError("https://example.com/a", 500, "server error"))
    assert await fetch_meta_summary(fetcher, "https://example.com/a", title="T", user_agent=UA) is None


@pytest.mark.asyncio
async def test_fetch_meta_summary_host_cooling_down_returns_none() -> None:
    until = datetime(2026, 11, 29, 13, 0, tzinfo=UTC)
    exc = HostCoolingDown("https://example.com/a", "example.com", until, "refused")
    fetcher = FakeFetcher(exc=exc)
    assert await fetch_meta_summary(fetcher, "https://example.com/a", title="T", user_agent=UA) is None


@pytest.mark.asyncio
async def test_fetch_meta_summary_robots_disallow_skips_fetch() -> None:
    fetcher = FakeFetcher(_result(_html(_GOOD_META)))
    robots = FakeRobots(allow=False)
    assert await fetch_meta_summary(fetcher, "https://example.com/a", title="T", robots=robots, user_agent=UA) is None
    assert fetcher.calls == []
    assert robots.asked == [UA]


@pytest.mark.asyncio
async def test_fetch_meta_summary_robots_allow_fetches() -> None:
    fetcher = FakeFetcher(_result(_html(_GOOD_META)))
    summary = await fetch_meta_summary(
        fetcher, "https://example.com/a", title="Stablecoin rules", robots=FakeRobots(True), user_agent=UA
    )
    assert summary is not None
    assert len(fetcher.calls) == 1


@pytest.mark.asyncio
async def test_fetch_meta_summary_reads_only_first_600_kb() -> None:
    padding = "<!-- " + ("x" * 700_000) + " -->"
    late = _html("", body=padding + _GOOD_META)
    fetcher = FakeFetcher(_result(late))
    assert await fetch_meta_summary(fetcher, "https://example.com/a", title="T", user_agent=UA) is None


@pytest.mark.asyncio
async def test_fetch_meta_summary_decodes_declared_charset() -> None:
    html = _html(
        '<meta property="og:description" content="Café owners in Zürich report record demand for espresso beans '
        'this autumn season."/>'
    )
    body = html.encode("latin-1")
    fetcher = FakeFetcher(_result(body, ctype="text/html; charset=iso-8859-1"))
    summary = await fetch_meta_summary(fetcher, "https://example.com/a", title="Espresso demand", user_agent=UA)
    assert summary is not None
    assert summary.startswith("Café owners in Zürich")


@pytest.mark.asyncio
async def test_fetch_meta_summary_unexpected_exception_returns_none() -> None:
    fetcher = FakeFetcher(exc=RuntimeError("boom"))
    assert await fetch_meta_summary(fetcher, "https://example.com/a", title="T", user_agent=UA) is None
