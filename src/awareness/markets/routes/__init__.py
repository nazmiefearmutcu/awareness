"""Pluggable v2 endpoints mounted on the ``/v1/markets`` router.

Each module listed in :data:`ROUTE_MODULES` exposes ``register(router, api)`` and adds its own
endpoints to the shared router (same prefix, same envelope via ``api.envelope``). A module that is
not present yet is skipped quietly; a module that fails to register is logged loudly and skipped so
one broken endpoint never takes the whole API down.
"""

from __future__ import annotations

import importlib
import logging
from typing import Any

log = logging.getLogger(__name__)

ROUTE_MODULES: tuple[str, ...] = (
    "status",        # GET /status — dataset-level freshness
    "regime",        # GET /sentiment/regime — composite risk appetite
    "positioning",   # GET /sentiment/positioning — COT, short volume, crypto derivatives, put/call
    "symbol",        # GET /sentiment/symbol/{symbol} — per-symbol sentiment card
    "expectations",  # GET /calendar/expectations — market-implied macro odds
    "earnings",      # GET /earnings/history/{symbol} — reported earnings (SEC 8-K 2.02, EPS actuals, KAP FR)
    "gate",          # GET /quality/gate — what the news quality gate did in a window
)


def register_extra_routes(router: Any, api: Any) -> list[str]:
    """Mount every available route module; returns the names that registered."""
    mounted: list[str] = []
    for name in ROUTE_MODULES:
        module_name = f"{__name__}.{name}"
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            if exc.name == module_name:
                log.debug("route module %s not present", module_name)
                continue
            log.error("route module %s failed to import: %s", module_name, exc)
            continue
        except Exception as exc:
            log.error("route module %s failed to import: %s", module_name, exc)
            continue
        try:
            module.register(router, api)
        except Exception as exc:
            log.error("route module %s failed to register: %s", module_name, exc)
            continue
        mounted.append(name)
    return mounted


__all__ = ["ROUTE_MODULES", "register_extra_routes"]
