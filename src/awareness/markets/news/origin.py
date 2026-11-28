"""Syndication origin and auto-generated content detection (spec 2026-11-29 section 4.3).

Promo and contributor content (Motley Fool, Zacks, InvestorPlace, ...) is often carried by hosts we rank higher.
Automated price blurbs carry no reporting. Both are detected here so the quality gate can cap them at ``low``.

The detector is a pure function of the item fields. Rules live in ``data/origin_rules.yaml``. Every match appends
an explainable reason (``syndicated:motley_fool(author)``, ``auto_generated:mw_outperforms``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

RULES_PATH = Path(__file__).resolve().parents[1] / "data" / "origin_rules.yaml"

_SUBSTANTIVE_SUMMARY_CHARS = 60
_FOOTER_TAIL_CHARS = 500  # syndication footers sit at the end of the body text
_FLAGS = re.IGNORECASE


@dataclass(frozen=True)
class OriginVerdict:
    origin: str | None  # syndicated origin id, e.g. "motley_fool"; None when native
    auto_generated: bool
    reasons: list[str] = field(default_factory=list)


def _compile(patterns: list[str] | None) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(p, _FLAGS) for p in (patterns or []))


def _any(patterns: tuple[re.Pattern[str], ...], text: str) -> bool:
    return bool(text) and any(p.search(text) for p in patterns)


@dataclass(frozen=True)
class _Origin:
    id: str
    publisher_ids: frozenset[str]
    not_when_publisher: frozenset[str]
    not_when_url: tuple[re.Pattern[str], ...]
    author: tuple[re.Pattern[str], ...]
    url_patterns: tuple[re.Pattern[str], ...]
    footer: tuple[re.Pattern[str], ...]
    title_carrier: tuple[re.Pattern[str], ...]


@dataclass(frozen=True)
class _Auto:
    id: str
    publishers: frozenset[str]
    title: tuple[re.Pattern[str], ...]
    text: tuple[re.Pattern[str], ...]
    require: frozenset[str]


class OriginDetector:
    """Detects syndicated origin and automated content for one news item."""

    def __init__(self, rules_path: Path | None = None) -> None:
        path = rules_path or RULES_PATH
        data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        carriers = data.get("carriers") or {}
        self._carrier_publishers = frozenset(carriers.get("publisher_ids") or [])
        self._carrier_urls = _compile(carriers.get("url_patterns"))
        self._origins = tuple(self._load_origin(o) for o in data.get("origins") or [])
        self._auto = tuple(self._load_auto(a) for a in data.get("auto_generated") or [])

    @staticmethod
    def _load_origin(raw: dict[str, Any]) -> _Origin:
        return _Origin(
            id=str(raw["id"]),
            publisher_ids=frozenset(raw.get("publisher_ids") or []),
            not_when_publisher=frozenset(raw.get("not_when_publisher") or []),
            not_when_url=_compile(raw.get("not_when_url")),
            author=_compile(raw.get("author")),
            url_patterns=_compile(raw.get("url_patterns")),
            footer=_compile(raw.get("footer")),
            title_carrier=_compile(raw.get("title_carrier")),
        )

    @staticmethod
    def _load_auto(raw: dict[str, Any]) -> _Auto:
        return _Auto(
            id=str(raw["id"]),
            publishers=frozenset(raw.get("publisher_ids") or []),
            title=_compile([raw["title"]] if raw.get("title") else []),
            text=_compile([raw["text"]] if raw.get("text") else []),
            require=frozenset(raw.get("require") or []),
        )

    def _is_carrier(self, publisher_id: str | None, url: str) -> bool:
        return publisher_id in self._carrier_publishers or _any(self._carrier_urls, url)

    def detect(
        self,
        *,
        title: str,
        url: str,
        author: str | None,
        summary: str | None,
        body_text: str | None,
        publisher_id: str | None,
    ) -> OriginVerdict:
        title = (title or "").strip()
        url = (url or "").strip()
        author = (author or "").strip()
        summary = (summary or "").strip()
        body = (body_text or "").strip()
        body_tail = body[-_FOOTER_TAIL_CHARS:]
        carrier = self._is_carrier(publisher_id, url)

        origin: str | None = None
        reasons: list[str] = []
        for rule in self._origins:
            if publisher_id in rule.not_when_publisher or _any(rule.not_when_url, url):
                continue
            found: list[str] = []
            if publisher_id is not None and publisher_id in rule.publisher_ids:
                found.append(f"syndicated:{rule.id}(publisher)")
            if _any(rule.author, author):
                found.append(f"syndicated:{rule.id}(author)")
            if _any(rule.url_patterns, url):
                found.append(f"syndicated:{rule.id}(url)")
            # Footer phrases may sit in the summary or the body tail. Brand names are never matched: a brand cited
            # in a native summary or body ("MarketBeat data shows ...") is a source citation, not a syndication marker.
            if _any(rule.footer, summary) or _any(rule.footer, body_tail):
                found.append(f"syndicated:{rule.id}(footer)")
            if carrier and _any(rule.title_carrier, title):
                found.append(f"syndicated:{rule.id}(title)")
            if found:
                if origin is None:
                    origin = rule.id
                reasons.extend(r for r in found if r not in reasons)

        auto = False
        has_body = bool(body)
        has_summary = len(summary) >= _SUBSTANTIVE_SUMMARY_CHARS and summary != title
        for rule in self._auto:
            if not self._auto_applies(rule, publisher_id, has_body, has_summary, carrier):
                continue
            hit = _any(rule.title, title) or _any(rule.text, f"{title} {summary}")
            if hit:
                auto = True
                reasons.append(f"auto_generated:{rule.id}")

        return OriginVerdict(origin=origin, auto_generated=auto, reasons=reasons)

    @staticmethod
    def _auto_applies(
        rule: _Auto, publisher_id: str | None, has_body: bool, has_summary: bool, carrier: bool
    ) -> bool:
        if rule.publishers and publisher_id not in rule.publishers:
            return False
        if "no_body" in rule.require and has_body:
            return False
        if "no_summary" in rule.require and has_summary:
            return False
        return not ("carrier" in rule.require and not carrier)


@lru_cache(maxsize=1)
def default_detector() -> OriginDetector:
    """Detector loaded from ``data/origin_rules.yaml`` (cached for the process)."""
    return OriginDetector()


__all__ = ["OriginDetector", "OriginVerdict", "default_detector"]
