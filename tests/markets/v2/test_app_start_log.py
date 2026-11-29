"""A failed background runner start is logged at ERROR, not left on an unretrieved task."""

from __future__ import annotations

import asyncio
import logging

import pytest

from awareness.markets.app import _log_start_failure


def test_failed_start_is_logged_with_traceback(caplog: pytest.LogCaptureFixture) -> None:
    async def boom() -> None:
        raise RuntimeError("runner could not start")

    async def go() -> None:
        task = asyncio.create_task(boom())
        task.add_done_callback(_log_start_failure)
        with pytest.raises(RuntimeError):
            await task
        await asyncio.sleep(0)  # done callbacks run on the next loop iteration

    with caplog.at_level(logging.ERROR, logger="awareness.markets.app"):
        asyncio.run(go())
    records = [r for r in caplog.records if r.getMessage() == "markets runner failed to start"]
    assert records and records[0].exc_info is not None
    assert "runner could not start" in str(records[0].exc_info[1])


def test_cancelled_start_is_not_logged_as_failure(caplog: pytest.LogCaptureFixture) -> None:
    async def forever() -> None:
        await asyncio.Event().wait()

    async def go() -> None:
        task = asyncio.create_task(forever())
        task.add_done_callback(_log_start_failure)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)

    with caplog.at_level(logging.ERROR, logger="awareness.markets.app"):
        asyncio.run(go())
    assert not [r for r in caplog.records if r.getMessage() == "markets runner failed to start"]
