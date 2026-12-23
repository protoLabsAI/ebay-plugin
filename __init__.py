"""ebay — Seller Hub drafts, deal monitoring and marketplace price research.

``register()`` is the only place plugin code runs. Host-only imports stay lazy so the test
suite imports every module with no protoAgent host present.
"""

from __future__ import annotations

import logging

log = logging.getLogger("protoagent.plugins.ebay")


def register(registry) -> None:
    cfg = registry.config or {}

    seller = None
    try:
        from .seller import Seller

        seller = Seller(cfg)
        seller.register(registry)
    except Exception:
        log.exception("[ebay] registering seller services failed")

    monitor = None
    try:
        from .sourcing import Monitor
        from .tools import _default_history_db

        monitor = Monitor(cfg, lambda: cfg.get("history_db") or _default_history_db())
        monitor.register(registry)
    except Exception:
        log.exception("[ebay] registering sourcing monitor failed")

    if monitor and hasattr(registry, "register_router"):
        try:
            from . import deals

            deals.register(registry, monitor)
        except Exception:
            log.exception("[ebay] registering deals view failed")

    try:
        from .tools import build_tools

        for t in build_tools(
            cfg,
            seller=seller,
            monitor=monitor,
            plugin_id=getattr(registry, "plugin_id", "ebay"),
            save_media=getattr(registry, "save_media", None),
            report_gap=getattr(registry, "report_setup_gap", None),
        ):
            registry.register_tool(t)
    except Exception:  # noqa: BLE001 — one bad contribution must not sink the rest
        log.exception("[ebay] registering tools failed")

    try:
        registry.register_skill_dir("skills")
    except Exception:  # noqa: BLE001
        log.exception("[ebay] registering skills failed")

    if hasattr(registry, "register_surface") and hasattr(registry, "report_setup_gap"):
        try:
            from .deletion import register_relay

            register_relay(registry, cfg)
        except Exception as exc:
            # Log only the type. The connection file contains private relay credentials.
            log.warning("[ebay] deletion receiver setup failed (%s)", type(exc).__name__)
            registry.report_setup_gap(
                "deletion", "Could not start the eBay account deletion receiver. Check the local relay configuration."
            )
    log.info("[ebay] registered")
