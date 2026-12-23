"""Seller tools and fast local sold-comparison lookups."""

from __future__ import annotations

import json
import sqlite3

from langchain_core.tools import tool

from .extract import Listing, summarize


def build_seller_tools(seller, history, domain):
    @tool
    def ebay_store(refresh: bool = False) -> str:
        """Read my actual connected eBay seller account, active listing counts, Inventory gaps, sales and earnings. Native APIs only. Refresh on request, otherwise reuse a 30-minute snapshot. Check stale and as_of."""
        return json.dumps(seller.query("store", refresh))

    @tool
    def ebay_my_listings(
        query: str = "",
        scope: str = "active",
        unsold_days: int = 0,
        limit: int = 30,
        offset: int = 0,
        refresh: bool = False,
    ) -> str:
        """Read my live eBay listings, prices and quantities. Scope active, unmatched (live without a unique Inventory match), stock_without_match (Inventory stock without a verified live ID or SKU), or local_not_live (local eBay IDs missing online). Set unsold_days to 1–89 for listings this old with no paid sale in that period. Search by title, SKU, eBay or Inventory ID. Follow next_offset. Prices in cents. Never changes stock."""
        return json.dumps(
            seller.query("listings", refresh, query=query, scope=scope, days=unsold_days, limit=limit, offset=offset)
        )

    @tool
    def ebay_my_sales(
        query: str = "", start: str = "", end: str = "", limit: int = 30, offset: int = 0, refresh: bool = False
    ) -> str:
        """Look up my own eBay order history and actual unit sold prices natively. Query by item title, SKU, eBay ID, Inventory ID or order number. Optional inclusive YYYY-MM-DD start/end within the last 90 days. Unit prices in cents. Use only comparable=true for pricing. Follow next_offset. This is personal history, not marketplace comps."""
        return json.dumps(seller.query("sales", refresh, query=query, start=start, end=end, limit=limit, offset=offset))

    @tool
    def ebay_earnings(start: str = "", end: str = "", refresh: bool = False) -> str:
        """Summarize my eBay Finances seller ledger in USD by transaction date. Use inclusive YYYY-MM-DD dates within 90 days, e.g. the previous calendar month. Includes sale credits, refunds, labels and held funds. Do not subtract fees twice or call this profit or payouts."""
        return json.dumps(seller.query("earnings", refresh, start=start, end=end))

    @tool
    def ebay_saved_comps(query: str = "", limit: int = 5) -> str:
        """Instant keyword search of previously observed marketplace SOLD searches. Never opens a browser. Empty query lists recent checks. Check dates, condition and search rewrites. For my own sale prices use ebay_my_sales. Fresh marketplace data still requires ebay_price_check."""
        try:
            store = history()
            if store is None:
                return json.dumps({"ok": False, "error": "Price history is unavailable."})
            checks = []
            for row in store.sold_checks(query, "ebay@" + domain.strip().lower(), max(1, min(limit, 20))):
                payload = json.loads(row["payload"])
                listings = [Listing(**x) for x in payload["listings"]]
                checks.append(
                    dict(
                        query=row["key"],
                        condition=row["condition"],
                        observed_at=row["seen_at"],
                        rewritten=bool(payload["meta"].get("query_rewritten")),
                        stats=summarize(listings),
                        sample=payload["listings"][:3],
                    )
                )
            return json.dumps(
                dict(
                    ok=True,
                    basis="Historical marketplace sold searches, not live quotes or your orders.",
                    checks=checks,
                )
            )
        except (sqlite3.Error, ValueError, KeyError, TypeError, AttributeError):
            return json.dumps({"ok": False, "error": "Could not read saved sold searches."})

    return [ebay_store, ebay_my_listings, ebay_my_sales, ebay_earnings, ebay_saved_comps]
