"""One-line, capped text for an exception that is shown in status reports and health rows.

Why: a provider or model-load error can carry a multi-kilobyte message (a whole HTML page or a traceback
dump). Status responses and the desktop UI must stay readable, so every stored error text is one line and
at most ``limit`` characters of message after the ``Type: `` prefix.
"""

from __future__ import annotations

DEFAULT_LIMIT = 300


def short_error(exc: BaseException, limit: int = DEFAULT_LIMIT) -> str:
    """``Type: message`` with the whitespace collapsed to single spaces and the message cut at ``limit``."""
    text = " ".join(str(exc).split())
    if len(text) > limit:
        text = text[:limit] + "…"
    return f"{type(exc).__name__}: {text}"
