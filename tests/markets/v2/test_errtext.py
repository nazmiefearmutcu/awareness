"""short_error: the one-line, capped exception text used by every NLP status field."""

from __future__ import annotations

from awareness.markets.errtext import short_error


def test_short_message_is_kept_whole() -> None:
    assert short_error(ValueError("bad value")) == "ValueError: bad value"


def test_whitespace_and_newlines_collapse_to_one_line() -> None:
    assert short_error(RuntimeError("a\n\n  b\tc")) == "RuntimeError: a b c"


def test_long_message_is_cut_with_ellipsis() -> None:
    text = short_error(OSError("z" * 1000), limit=300)
    assert text == "OSError: " + "z" * 300 + "…"


def test_limit_applies_to_message_only() -> None:
    assert short_error(ValueError("k" * 20), limit=10) == "ValueError: " + "k" * 10 + "…"
