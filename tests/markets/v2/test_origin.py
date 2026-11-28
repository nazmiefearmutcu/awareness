"""Syndication origin and auto-generated content detection (spec 4.3)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from awareness.markets.news.origin import OriginDetector, default_detector

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "v2" / "origin" / "examples.json"
BODY = "Full article body text, present in the store."


def _detect(
    detector: OriginDetector,
    *,
    title: str = "",
    url: str = "https://example.com/story",
    author: str | None = None,
    summary: str | None = None,
    body_text: str | None = None,
    publisher_id: str | None = None,
):
    return detector.detect(
        title=title,
        url=url,
        author=author,
        summary=summary,
        body_text=body_text,
        publisher_id=publisher_id,
    )


@pytest.fixture(scope="module")
def detector() -> OriginDetector:
    return OriginDetector()


def test_fixture_has_enough_labelled_examples() -> None:
    examples = json.loads(FIXTURE.read_text(encoding="utf-8"))["examples"]
    positives = [e for e in examples if e["expected_origin"] or e["expected_auto"]]
    negatives = [e for e in examples if not e["expected_origin"] and not e["expected_auto"]]
    assert len(positives) >= 40
    assert len(negatives) >= 40
    assert all("body_text" not in e for e in examples)


def test_precision_and_recall_on_real_examples(detector: OriginDetector) -> None:
    examples = json.loads(FIXTURE.read_text(encoding="utf-8"))["examples"]
    false_positives: list[str] = []
    misses: list[str] = []
    for e in examples:
        verdict = _detect(
            detector,
            title=e["title"],
            url=e["url"],
            author=e["author"],
            summary=e["summary"],
            body_text=BODY if e["has_body"] else None,
            publisher_id=e["publisher_id"],
        )
        if e["expected_origin"] and verdict.origin != e["expected_origin"]:
            misses.append(
                f"{e['id']} origin {verdict.origin!r} != {e['expected_origin']!r}: {e['title'][:60]}"
            )
        if e["expected_auto"] and not verdict.auto_generated:
            misses.append(f"{e['id']} auto missed: {e['title'][:60]}")
        if not e["expected_origin"] and verdict.origin is not None:
            false_positives.append(f"{e['id']} origin {verdict.origin}: {e['title'][:60]} {verdict.reasons}")
        if not e["expected_auto"] and verdict.auto_generated:
            false_positives.append(f"{e['id']} auto: {e['title'][:60]} {verdict.reasons}")
    assert misses == []
    assert false_positives == []


# --- Syndicated origin rule families -------------------------------------------------------------------------------


def test_motley_fool_author_byline(detector: OriginDetector) -> None:
    v = _detect(detector, title="Some stock", author="The Motley Fool", publisher_id="nasdaq")
    assert v.origin == "motley_fool"
    assert v.auto_generated is False
    assert v.reasons == ["syndicated:motley_fool(author)"]


def test_motley_fool_feed_address_byline(detector: OriginDetector) -> None:
    v = _detect(detector, author="newsfeedback@fool.com (Jane Doe)", publisher_id="motley_fool")
    assert v.origin == "motley_fool"
    assert "syndicated:motley_fool(author)" in v.reasons


def test_motley_fool_url(detector: OriginDetector) -> None:
    v = _detect(detector, url="https://www.fool.com/investing/2026/11/07/some-story/", title="Plain title")
    assert v.origin == "motley_fool"
    assert v.reasons == ["syndicated:motley_fool(url)"]


def test_motley_fool_footer_in_body(detector: OriginDetector) -> None:
    v = _detect(
        detector,
        title="Plain title",
        body_text="Analyst notes. The Motley Fool has positions in Apple. The Motley Fool recommends Nvidia.",
    )
    assert v.origin == "motley_fool"
    assert v.reasons == ["syndicated:motley_fool(footer)"]


def test_motley_fool_title_pattern_needs_carrier(detector: OriginDetector) -> None:
    title = "3 Stocks to Buy Before the Year Ends"
    on_carrier = _detect(detector, title=title, publisher_id="globe_and_mail")
    off_carrier = _detect(
        detector, title=title, url="https://www.example-blog.org/post", publisher_id="reddit"
    )
    assert on_carrier.origin == "motley_fool"
    assert on_carrier.reasons == ["syndicated:motley_fool(title)"]
    assert off_carrier.origin is None


def test_carrier_detected_from_url_host(detector: OriginDetector) -> None:
    v = _detect(
        detector,
        title="Micron vs. Nvidia: Which AI Stock Is a Better Buy for 2027?",
        url="https://finance.yahoo.com/news/micron-vs-nvidia-123.html",
        publisher_id=None,
    )
    assert v.origin == "motley_fool"


def test_publisher_id_is_its_own_origin(detector: OriginDetector) -> None:
    v = _detect(
        detector, title="Plain title", url="https://www.investorplace.com/x/", publisher_id="investorplace"
    )
    assert v.origin == "investorplace"
    assert v.reasons[0] == "syndicated:investorplace(publisher)"


def test_zacks_title_on_carrier(detector: OriginDetector) -> None:
    v = _detect(
        detector, title="The Zacks Analyst Blog Highlights Microsoft, Amazon", publisher_id="globe_and_mail"
    )
    assert v.origin == "zacks"
    assert v.reasons == ["syndicated:zacks(title)"]


def test_zacks_author_and_footer(detector: OriginDetector) -> None:
    by_author = _detect(detector, author="Zacks Equity Research", title="Plain")
    by_footer = _detect(
        detector, title="Plain", summary="Analysts like the stock. Zacks Rank #1 (Strong Buy)."
    )
    assert by_author.origin == "zacks"
    assert by_footer.origin == "zacks"
    assert by_footer.reasons == ["syndicated:zacks(footer)"]


def test_brand_only_origins_match_on_url_not_body_mentions(detector: OriginDetector) -> None:
    # Brand-only origins are identified by host, never by a brand name in the body.
    simply = _detect(detector, title="Plain", url="https://simplywall.st/stocks/us/tech/foo")
    gf = _detect(detector, title="Plain", url="https://www.gurufocus.com/news/123/foo")
    twentyfour = _detect(detector, title="Plain", url="https://247wallst.com/investing/2026/11/07/foo/")
    assert simply.origin == "simply_wall_st"
    assert gf.origin == "gurufocus"
    assert twentyfour.origin == "24_7_wall_st"
    assert simply.reasons == ["syndicated:simply_wall_st(url)"]


def test_marketbeat_by_author(detector: OriginDetector) -> None:
    mb = _detect(detector, title="Plain", author="MarketBeat Staff")
    assert mb.origin == "marketbeat"
    assert mb.reasons == ["syndicated:marketbeat(author)"]


def test_native_body_tail_brand_citation_is_not_flagged(detector: OriginDetector) -> None:
    # A native story that cites brand names in its final paragraph is a citation, not a syndication footer.
    body = (
        "Shares of the lender rose after it reported stronger deposit growth. "
        + "Management said net interest margin should hold steady next year. " * 12
        + "Ratings data from MarketBeat, GuruFocus, Simply Wall St, Kiplinger, TipRanks, Insider Monkey and "
        "the Zacks Rank were cited in the coverage."
    )
    v = _detect(detector, title="Lender reports deposit growth", body_text=body, publisher_id="reuters")
    assert v.origin is None
    assert v.reasons == []


def test_native_summary_citations_of_brands_are_not_flagged(detector: OriginDetector) -> None:
    # Brand names inside a native summary are citations of a data source, not syndication footers.
    for summary in (
        "MarketBeat data shows analysts raised their targets on the stock this week.",
        "Simply Wall St data indicates the balance sheet is stable, according to the screen.",
        "Insight from GuruFocus screens suggests the valuation is stretched.",
        "Kiplinger's survey ranks the region among the best places to retire.",
        "Insider Monkey tallies show hedge funds trimmed their positions last quarter.",
    ):
        v = _detect(detector, title="Native story", summary=summary, publisher_id="reuters")
        assert v.origin is None, summary
        assert v.reasons == [], summary


def test_motley_fool_key_points_header_is_not_a_footer(detector: OriginDetector) -> None:
    # "Key Points" opens Fool bodies; a long native body that starts with it must not be flagged by that phrase.
    long_body = "Key Points\n" + "The company reported revenue growth and raised its outlook. " * 30
    v = _detect(detector, title="Company raises outlook", body_text=long_body, publisher_id="reuters")
    assert v.origin is None
    assert v.reasons == []


def test_benzinga_is_syndication_only_off_its_own_host(detector: OriginDetector) -> None:
    footer = "The post Foo appeared first on Benzinga."
    native = _detect(
        detector,
        title="Foo",
        summary=footer,
        url="https://www.benzinga.com/money/foo",
        publisher_id="benzinga",
    )
    carried = _detect(
        detector, title="Foo", summary=footer, url="https://www.example.com/foo", publisher_id="yahoo"
    )
    assert native.origin is None
    assert carried.origin == "benzinga"


def test_seeking_alpha_is_syndication_only_off_its_own_host(detector: OriginDetector) -> None:
    own = _detect(
        detector,
        title="Foo declares dividend",
        url="https://seekingalpha.com/news/1-foo",
        publisher_id="seeking_alpha",
    )
    carried = _detect(
        detector,
        title="Foo",
        summary="This note was originally published on Seeking Alpha.",
        publisher_id="nasdaq",
    )
    assert own.origin is None
    assert carried.origin == "seeking_alpha"


def test_native_outlet_items_are_not_flagged(detector: OriginDetector) -> None:
    native = _detect(
        detector,
        title="Bank of Japan holds rates steady as yen weakens",
        url="https://www.cnbc.com/2026/11/07/boj-holds-rates.html",
        author="Jane Reporter",
        summary="The central bank kept its policy rate unchanged on Friday.",
        body_text=BODY,
        publisher_id="cnbc",
    )
    assert native.origin is None
    assert native.auto_generated is False
    assert native.reasons == []


# --- Auto-generated rule families ------------------------------------------------------------------------------------


def test_marketwatch_outperforms_competitors_is_auto(detector: OriginDetector) -> None:
    v = _detect(
        detector,
        title="Broadcom Inc. stock outperforms competitors on strong trading day",
        publisher_id="marketwatch",
    )
    assert v.auto_generated is True
    assert v.reasons == ["auto_generated:mw_outperforms"]
    assert v.origin is None


def test_marketwatch_underperforms_market_is_auto(detector: OriginDetector) -> None:
    v = _detect(
        detector,
        title="Acme Corp. stock underperforms the market on weak trading day",
        publisher_id="marketwatch",
    )
    assert v.auto_generated is True


def test_share_move_blurb_needs_no_body(detector: OriginDetector) -> None:
    title = "Shares rise 3% on strong trading session"
    blurb = _detect(detector, title=title, publisher_id="marketwatch")
    with_body = _detect(detector, title=title, publisher_id="marketwatch", body_text=BODY)
    assert blurb.auto_generated is True
    assert blurb.reasons == ["auto_generated:mw_shares_move"]
    assert with_body.auto_generated is False


def test_stock_price_today_and_price_prediction_are_auto(detector: OriginDetector) -> None:
    today = _detect(detector, title="Apple stock price today: live quote and chart")
    predicted = _detect(
        detector, title="Toncoin (TON) Price Prediction 2025, 2026, 2030", publisher_id="benzinga"
    )
    assert today.auto_generated is True
    assert predicted.auto_generated is True
    assert predicted.reasons == ["auto_generated:price_prediction"]


def test_percent_move_blurb_needs_no_body(detector: OriginDetector) -> None:
    # Deliberate deviation from the brief (see origin_rules.yaml): a body-bearing native story must not be flagged.
    # Regression: a Straits Times story "ST Engineering Q3 revenue rises 9% to $3.4 billion" with a body is native.
    title = "Gold rises 1.5% to $2,650 on rate-cut bets"
    assert _detect(detector, title=title).auto_generated is True
    assert _detect(detector, title=title, body_text=BODY).auto_generated is False
    native = _detect(
        detector,
        title="ST Engineering Q3 revenue rises 9% to $3.4 billion, declares interim dividend",
        summary="The group posted higher revenue from its aerospace and defence segments in the quarter.",
        body_text=BODY,
        publisher_id="straits_times",
    )
    assert native.auto_generated is False


def test_live_blog_shell_needs_no_body_and_no_substantive_summary(detector: OriginDetector) -> None:
    # A shell has neither a body nor a substantive summary (summary >= 60 chars and not the title).
    shell = _detect(detector, title="Stock Market Today: Dow falls at the open")
    short_summary = _detect(
        detector, title="Stock Market Today: Dow falls at the open", summary="Stocks slid at the open."
    )
    with_summary = _detect(
        detector,
        title="Stock Market Today: Dow falls at the open",
        summary="Stocks slid at the open after weaker-than-expected payroll data landed overnight.",
    )
    with_body = _detect(detector, title="Stock Market Today: Dow falls at the open", body_text=BODY)
    assert shell.auto_generated is True
    assert shell.reasons == ["auto_generated:live_blog_shell"]
    assert short_summary.auto_generated is True
    assert with_summary.auto_generated is False
    assert with_body.auto_generated is False


def test_native_live_blog_title_with_substantive_summary_is_not_flagged(detector: OriginDetector) -> None:
    # Regression: a native Benzinga "Stock Market Today:" story with a 1199-char summary and no body is not a shell.
    v = _detect(
        detector,
        title="Stock Market Today: Dow Jones, S&P 500 Futures Trade Mixed as Scott Bessent Presses Nvidia",
        url="https://www.benzinga.com/markets/equities/26/11/63259862/stock-market-today-dow-jones",
        summary="Futures were mixed in early trading. " * 40,
        publisher_id="benzinga",
    )
    assert v.auto_generated is False
    assert v.origin is None
    assert v.reasons == []


def test_price_prediction_is_restricted_to_price_page_publishers(detector: OriginDetector) -> None:
    # Livemint runs "price prediction" titles on real reporting with a body; it must not be flagged.
    native = _detect(
        detector,
        title="Gold price prediction 2027: Should investors buy yellow metal now?",
        url="https://www.livemint.com/market/gold-price-prediction-2027",
        summary="Gold has rallied this year as central banks kept buying, and analysts are divided on 2027 targets.",
        body_text=BODY,
        publisher_id="livemint",
    )
    assert native.auto_generated is False
    assert native.reasons == []
    price_page = _detect(
        detector,
        title="Toncoin (TON) Price Prediction 2025, 2026, 2030",
        summary="Toncoin price prediction and forecast for the next years.",
        body_text=BODY,
        publisher_id="benzinga",
    )
    assert price_page.auto_generated is True


def test_earnings_blurb_needs_carrier_and_no_body(detector: OriginDetector) -> None:
    title = "Acme Corp. (ACME) Q3 EPS Beat Estimates by 5 Cents"
    on_carrier = _detect(detector, title=title, publisher_id="nasdaq")
    off_carrier = _detect(detector, title=title, url="https://www.example-blog.org/x", publisher_id="reddit")
    assert on_carrier.auto_generated is True
    assert on_carrier.reasons == ["auto_generated:earnings_blurb"]
    assert off_carrier.auto_generated is False
    assert _detect(detector, title=title, publisher_id="nasdaq", body_text=BODY).auto_generated is False


def test_turkish_automated_summaries_need_no_body(detector: OriginDetector) -> None:
    opening = _detect(
        detector,
        title="Borsa günü tamamladı",
        summary="Borsa İstanbul'da günün ilk yarısında BIST 100 endeksi yüzde 0,4 yükseldi.",
    )
    daily = _detect(
        detector,
        title="BIST 100 endeksi günü 11.214 puan seviyesinde tamamladı",
        summary="Kısa özet.",
    )
    assert opening.auto_generated is True
    assert opening.reasons == ["auto_generated:tr_borsa_first_half"]
    assert daily.auto_generated is True
    assert daily.reasons == ["auto_generated:tr_bist100_daily"]
    assert _detect(detector, title="BIST 100 endeksi günü puan", body_text=BODY).auto_generated is False


def test_empty_fields_are_safe(detector: OriginDetector) -> None:
    v = _detect(detector, title="", url="", author=None, summary=None, body_text=None, publisher_id=None)
    assert v.origin is None
    assert v.auto_generated is False
    assert v.reasons == []


def test_default_detector_is_cached_and_loads_rules() -> None:
    first = default_detector()
    assert first is default_detector()
    assert (
        first.detect(
            title="x", url="", author="The Motley Fool", summary=None, body_text=None, publisher_id=None
        ).origin
        == "motley_fool"
    )


def test_custom_rules_file_is_honoured(tmp_path: Path) -> None:
    rules = tmp_path / "rules.yaml"
    rules.write_text(
        "carriers:\n  publisher_ids: [acme]\norigins:\n  - id: acme_promo\n    author: ['Acme Promo']\n"
        "auto_generated:\n  - id: any_pct\n    title: 'up [0-9]+%'\n    require: [carrier]\n",
        encoding="utf-8",
    )
    det = OriginDetector(rules)
    assert _detect(det, author="Acme Promo Desk").origin == "acme_promo"
    assert _detect(det, title="Shares up 4%", publisher_id="acme").auto_generated is True
    assert _detect(det, title="Shares up 4%", publisher_id="other").auto_generated is False


def test_mid_article_citation_is_not_a_syndication_footer(detector: OriginDetector) -> None:
    # A native story that cites a research firm mid-article is not syndicated content.
    body = (
        "Shares of the miner rose after results. Revenue was about 27% above the Zacks Investment Research consensus "
        "estimate, analysts said. " + "Management outlined its capacity plans for next year. " * 20
    )
    assert (
        _detect(detector, title="Miner posts profit", body_text=body, publisher_id="mining_com").origin
        is None
    )
    tail = body + " Zacks Rank #2 (Buy)."
    assert (
        _detect(detector, title="Miner posts profit", body_text=tail, publisher_id="mining_com").origin
        == "zacks"
    )


def test_reddit_mention_of_a_research_site_is_not_flagged(detector: OriginDetector) -> None:
    v = _detect(
        detector,
        title="What are your favorite websites for stock research?",
        summary="Besides the usual Seeking Alpha, Trading view and Finviz, what do you use?",
        publisher_id="reddit",
    )
    assert v.origin is None
