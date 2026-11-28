"""Back off from api.nasdaq.com while it refuses this client.

Since 2026-11-09 Nasdaq's edge answers every request from this service with ``403 Access Denied``
(curl from the same machine still gets 200, so the refusal is aimed at this client, not the data).
Hammering it with a few hundred requests per run does not help and can only prolong the block, so
the first 403 stops the run and marks the host blocked for ``COOLDOWN``. During the cooldown the
Nasdaq collectors raise straight away with the reason, which is what their health rows show.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from awareness.markets.http import FetchError

BLOCK_KEY = "nasdaq.blocked_until"
COOLDOWN = timedelta(hours=6)


class NasdaqBlocked(RuntimeError):
    """Nasdaq refuses this client; raised instead of sending more requests."""


def is_access_denied(exc: BaseException) -> bool:
    return isinstance(exc, FetchError) and exc.status == 403


def check_not_blocked(store: Any, now: datetime) -> None:
    """Raise ``NasdaqBlocked`` while a previous 403 cooldown is running."""
    raw = store.kv_get(BLOCK_KEY)
    if not raw:
        return
    try:
        until = datetime.fromisoformat(str(raw))
    except ValueError:
        return
    if now < until:
        raise NasdaqBlocked(
            f"api.nasdaq.com refuses this client (403 Access Denied); next attempt after {until.isoformat()}"
        )


def mark_blocked(store: Any, now: datetime) -> datetime:
    until = now + COOLDOWN
    store.kv_set(BLOCK_KEY, until.isoformat())
    return until
