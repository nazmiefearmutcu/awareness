"""Frozen entry point of the awareness-markets sidecar (PyInstaller).

The showme installer ships this bundle next to its own sidecar and starts it with
``--port 8086``. Settings come from ``AW_MARKETS_*`` environment variables; the
showme client sets ``AW_MARKETS_DATA_DIR`` (per-user, writable) and ``HF_HOME``
(model cache) before it launches the process.
"""

from __future__ import annotations

import multiprocessing
import os
import sys


def _default_data_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "showme", "awareness")


def main() -> None:
    multiprocessing.freeze_support()
    if getattr(sys, "frozen", False):
        # A frozen build has no repository next to it: never fall back to <repo>/data.
        data_dir = os.environ.setdefault("AW_MARKETS_DATA_DIR", _default_data_dir())
        os.makedirs(data_dir, exist_ok=True)
        os.environ.setdefault("HF_HOME", os.path.join(data_dir, "hf"))
    from awareness.markets.app import run

    run()


if __name__ == "__main__":
    main()
