"""Local read models over eBay seller data. No writes to Inventory, orders or listings."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import tempfile
import threading
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import seller_api
from .drafts import SellerError

_TTL = timedelta(minutes=30)


def _matches(row, query):
    text = " ".join(str(row.get(k) or "") for k in ("item_id", "title", "name", "sku", "inventory_id", "order_id"))
    text += " " + " ".join(row.get("variant_skus", []))
    return all(word in text.casefold() for word in query.casefold().split())


def _page(rows, offset, limit):
    if offset < 0 or not 1 <= limit <= 100:
        raise SellerError("Use offset >= 0 and a limit from 1 to 100.")
    return dict(
        total=len(rows),
        rows=rows[offset : offset + limit],
        next_offset=offset + limit if offset + limit < len(rows) else None,
    )


def _local_index():
    try:
        from graph import sdk

        lookup = sdk.service("inventory.ebay_index")
        return lookup() if lookup else None
    except Exception:
        return None


def reconcile(data, index):
    """Link exact IDs only. Never infer stock identity from a similar product title."""
    if index is None:
        data["inventory"] = {"available": False}
        return
    items = index["items"]
    links = index["links"]
    matched = set()
    active = set()
    for row in data["listings"] + data["sales"]:
        candidates = set(links.get(row["item_id"], []))
        if row.get("sku") in items:
            candidates.add(row["sku"])
        if len(candidates) == 1:
            row["inventory_id"] = next(iter(candidates))
        elif candidates:
            row["conflict"] = True
    for row in data["listings"]:
        active.add(row["item_id"])
        if key := row.get("inventory_id"):
            matched.add(key)
            row["stock_status"] = items[key]["status"]
    missing = [
        {"inventory_id": key, **value}
        for key, value in items.items()
        if value["status"] in ("available", "listed") and value["quantity"] > 0 and key not in matched
    ]
    data["inventory"] = {
        "available": True,
        "unmatched_listings": sum("inventory_id" not in r for r in data["listings"]),
        "stock_without_match": missing,
        "local_listings_not_live": sorted(set(index["active"]) - active),
    }


def _period(data, start, end, zone):
    tz = ZoneInfo(zone)

    def day(instant):
        return datetime.fromisoformat(instant).astimezone(tz).date()

    first, last = day(data["history_from"]), day(data["as_of"])
    lo = date.fromisoformat(start) if start else first
    hi = date.fromisoformat(end) if end else last
    if lo > hi or lo < first or hi > last:
        raise SellerError(f"Use dates within the synced window {first} through {last} ({zone}).")
    return (lambda ts: lo <= day(ts) <= hi), dict(
        start=str(lo), end=str(hi), timezone=zone, partial_first_day=lo == first, partial_last_day=hi == last
    )


def sales(data, query, start, end, zone, offset, limit):
    inside, period = _period(data, start, end, zone)
    rows = [r for r in data["sales"] if inside(r["created"]) and _matches(r, query)]
    eligible = [r for r in rows if r["comparable"]]
    return dict(
        period=period,
        paid_orders=len({r["order_id"] for r in eligible}),
        units=sum(r["quantity"] for r in eligible),
        excluded_lines=len(rows) - len(eligible),
        item_gross_usd=sum(r["unit_cents"] * r["quantity"] for r in eligible) / 100,
        basis="Own sales by order creation date. Gross excludes unpaid, cancelled, returned or refunded lines, shipping and tax. Unit prices in cents.",
        **_page(sorted(rows, key=lambda x: x["created"], reverse=True), offset, limit),
    )


def earnings(data, start, end, zone):
    if "transactions" not in data:
        raise SellerError(data.get("finance_error", "Finances unavailable."))
    inside, period = _period(data, start, end, zone)
    amounts = Counter()
    excluded = Counter()
    fees = held = 0
    for row in data["transactions"]:
        if not inside(row["date"]):
            continue
        kind = row["kind"]
        if kind not in {"SALE", "REFUND", "SHIPPING_LABEL", "NON_SALE_CHARGE", "DISPUTE", "CREDIT"}:
            excluded[kind] += 1
            continue
        amounts[kind] += row["cents"]
        if kind == "SALE":
            fees += row["fee_cents"] or 0
            if row["status"] == "FUNDS_ON_HOLD":
                held += row["cents"]
    return dict(
        period=period,
        net_activity_usd=sum(amounts.values()) / 100,
        activity_usd={k: v / 100 for k, v in amounts.items()},
        sale_fees_reported_usd=fees / 100,
        sale_credits_on_hold_usd=held / 100,
        excluded_transactions=dict(excluded),
        basis="Signed seller ledger movements by transaction date. Sale fees are informational, never subtract twice. Includes held credits. Excludes purchases, payouts, cost of goods and off-eBay expenses. Not profit or cash paid out.",
    )


def listings(data, query, scope, days, offset, limit):
    if scope not in ("active", "unmatched", "stock_without_match", "local_not_live"):
        raise SellerError("Use active, unmatched, stock_without_match or local_not_live.")
    inv = data["inventory"]
    if scope != "active" and not inv["available"]:
        raise SellerError("Enable the compatible Inventory plugin for reconciliation.")
    asof = datetime.fromisoformat(data["as_of"])
    if days < 0 or asof - timedelta(days=days) < datetime.fromisoformat(data["history_from"]):
        raise SellerError("Use 0–89 full days of seller history.")
    if scope == "stock_without_match":
        rows = inv["stock_without_match"]
    elif scope == "local_not_live":
        rows = [dict(item_id=x) for x in inv["local_listings_not_live"]]
    else:
        rows = [r for r in data["listings"] if scope == "active" or "inventory_id" not in r]
    if days:
        if scope not in ("active", "unmatched"):
            raise SellerError("Days without sales requires active eBay listings.")
        cutoff = asof - timedelta(days=days)
        rows = [
            r
            for r in rows
            if datetime.fromisoformat(r["started"]) <= cutoff
            and (not r["last_paid_sale"] or datetime.fromisoformat(r["last_paid_sale"]) < cutoff)
        ]
    return dict(
        scope=scope,
        basis="USD cents. Exact listing ID or SKU matches only. Unmatched does not prove unlisted. Age and sales are for the current listing ID.",
        **_page([r for r in rows if _matches(r, query)], offset, limit),
    )


class Seller:
    def __init__(self, cfg, root=None):
        self.cfg = cfg
        self.root = root
        self.refresh_lock = threading.Lock()
        self.zone = cfg.get("watch_timezone") or "UTC"

    def _path(self):
        if not self.cfg.get("seller_token"):
            raise SellerError("Connect your seller account in eBay Merchant settings.")
        if self.root is None:
            from graph import sdk

            self.root = sdk.plugin_store(plugin_id="ebay")
        # Never serve a different seller's cache after changing credentials.
        return Path(self.root) / "seller-snapshot.json"

    def _key(self):
        return hashlib.sha256((str(self.cfg.get("client_id")) + "\0" + self.cfg["seller_token"]).encode()).hexdigest()

    def _write(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf8", dir=path.parent, delete=False) as f:
            temp = Path(f.name)
            try:
                json.dump({"credential": self._key(), "data": data}, f)
                f.close()
                os.replace(temp, path)
            finally:
                temp.unlink(missing_ok=True)

    def snapshot(self, refresh=False, *, local_only=False):
        """Return a buyer-free snapshot. A failed refresh never replaces prior data."""
        path = self._path()
        # os.replace gives readers either complete file. Opening Inventory never
        # waits for a poll or a manual sync to finish its network requests.
        with contextlib.nullcontext() if local_only else self.refresh_lock:
            now = datetime.now(UTC)
            data = None
            age = timedelta.max
            try:
                cache = json.loads(path.read_text(encoding="utf8"))
                if cache["credential"] == self._key():
                    saved = cache["data"]
                    age = now - datetime.fromisoformat(saved["as_of"])
                    if timedelta() <= age <= timedelta(hours=24):
                        data = saved
            except (FileNotFoundError, ValueError, KeyError, TypeError):
                pass
            if local_only and not data:
                raise SellerError("Ask Merchant to sync the eBay account first.")
            if not local_only and (not data or refresh or age >= _TTL):
                try:
                    updated = seller_api.fetch(self.cfg, now)
                    self._write(path, updated)
                    data = updated
                    age = timedelta()
                except (SellerError, *seller_api.INVALID, OSError) as exc:
                    reason = (
                        str(exc)
                        if isinstance(exc, SellerError)
                        else "eBay sync failed. Check API access or retry later."
                    )
                    if not data or age > timedelta(hours=24):
                        raise SellerError(reason) from None
                    data["refresh_error"] = reason
            data["stale"] = age >= _TTL or "refresh_error" in data
        last = {}
        for sale in data["sales"]:
            if sale["comparable"]:
                key = sale["item_id"]
                last[key] = max(last.get(key, ""), sale["created"])
        for row in data["listings"]:
            row["last_paid_sale"] = last.get(row["item_id"])
        reconcile(data, _local_index())
        return data

    def query(self, report, refresh=False, **opts):
        try:
            data = self.snapshot(refresh)
            meta = {
                k: data[k] for k in ("as_of", "history_from", "stale", "refresh_error", "finance_error") if k in data
            }
            if report == "listings":
                result = listings(data, **opts)
            elif report == "sales":
                result = sales(data, zone=self.zone, **opts)
            elif report == "earnings":
                result = earnings(data, zone=self.zone, **opts)
            else:
                inv = data["inventory"]
                result = dict(
                    seller=data["seller"],
                    active_listings=len(data["listings"]),
                    inventory_connected=inv["available"],
                    unmatched_listings=inv.get("unmatched_listings"),
                    stock_without_match=len(inv["stock_without_match"]) if inv["available"] else None,
                    local_not_live=len(inv["local_listings_not_live"]) if inv["available"] else None,
                    sales=sales(data, "", "", "", self.zone, 0, 1),
                )
                del result["sales"]["rows"], result["sales"]["next_offset"]
                if "transactions" in data:
                    result["earnings"] = earnings(data, "", "", self.zone)
            return {"ok": True, **meta, **result}
        except SellerError as exc:
            return {"ok": False, "error": str(exc)}
        except (ValueError, ZoneInfoNotFoundError, OverflowError):
            return {"ok": False, "error": "Use ISO dates (YYYY-MM-DD), a valid timezone and supported day count."}
        except (OSError, KeyError, TypeError, ImportError):
            return {"ok": False, "error": "Seller snapshot unavailable. Check the plugin settings and storage."}

    def inventory_view(self, *, refresh=False):
        """Synchronous seller read for Inventory. Only an explicit refresh requests eBay data."""
        try:
            data = self.snapshot(refresh, local_only=not refresh)
            keep = (
                "finance_error",
                "seller",
                "as_of",
                "history_from",
                "stale",
                "refresh_error",
                "listings",
                "sales",
                "inventory",
            )
            result = {"ok": True, **{k: data[k] for k in keep if k in data}}
            if "transactions" in data:
                result["earnings"] = earnings(data, "", "", self.zone)
            return result
        except SellerError as exc:
            return {"ok": False, "error": str(exc)}
        except (OSError, ValueError, KeyError, TypeError):
            return {"ok": False, "error": "Could not read the eBay seller snapshot."}

    def register(self, registry):
        if hasattr(registry, "register_service"):
            registry.register_service("seller_snapshot", self.inventory_view)
        if not self.cfg.get("seller_sync") or not hasattr(registry, "register_surface"):
            return
        stop = asyncio.Event()

        async def poll():
            while not stop.is_set():
                delay = _TTL.total_seconds()
                try:
                    result = await asyncio.to_thread(self.query, "store")
                    message = result.get("error") or result.get("refresh_error") or result.get("finance_error")
                    if result.get("as_of") and not result.get("stale"):
                        due = datetime.fromisoformat(result["as_of"]) + _TTL
                        delay = max(1, (due - datetime.now(UTC)).total_seconds())
                except Exception:
                    message = "Could not refresh seller data. Check seller authorization."
                registry.report_setup_gap("seller_sync", message)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=delay)

        registry.register_surface(lambda: asyncio.create_task(poll()), stop=stop.set, name="ebay-seller-sync")
