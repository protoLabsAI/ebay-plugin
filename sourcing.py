"""Native eBay sourcing. Only opted-in volume checks use the browser."""

from __future__ import annotations

import asyncio
import contextlib
import math
import re
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from statistics import median

from .browse import Browse, BrowseError, _listing
from .fees import Costs, net_proceeds, schedule_from_config
from .history import PriceHistory
from .merchant import cents, criteria, rank
from .volume import Volume, quantity
from .watches import WatchChanged, Watches


def filters(
    query="",
    max_total=0,
    condition="any",
    seller="",
    us_only=False,
    strict=False,
    discount_pct=0,
    resale=0,
    postage=None,
    min_profit=0,
    all_words=False,
    exclude_phrases="",
):
    """A zero ceiling means any price. Strict applies to delivered USD, before tax."""
    seller = seller.strip()
    if seller and not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", seller):
        raise ValueError("Enter an eBay seller username.")
    query = " ".join(query.split())
    base = criteria(query or ("seller" if seller else ""), max_total or 1, condition)
    if not 0 <= discount_pct < 100:
        raise ValueError("Use a discount from 0 to under 100 percent.")
    if not query and discount_pct and not resale:
        raise ValueError("A seller-only discount needs an explicit resale estimate.")
    if min_profit and postage is None:
        raise ValueError("Supply outbound postage to filter on estimated profit.")
    if len(exclude_phrases) > 300:
        raise ValueError("Use up to 300 characters of comma-separated title exclusions.")
    excluded = sorted({phrase.strip().casefold() for phrase in exclude_phrases.split(",") if phrase.strip()})
    if strict and not max_total:
        raise ValueError("A strict price limit needs a maximum.")
    return dict(
        base,
        query=query,
        max_total=cents(max_total) / 100,
        seller=seller.lower(),
        us_only=us_only,
        strict=strict,
        discount_pct=discount_pct,
        resale=cents(resale) / 100,
        postage=None if postage is None else cents(postage) / 100,
        min_profit=cents(min_profit) / 100,
        all_words=all_words,
        **({"exclude_phrases": ", ".join(excluded)} if excluded else {}),
    )


def reference(watch, path):
    """An explicit target or a recent, exact, non-rewritten USD sold search."""
    if watch.get("resale"):
        return {"amount": watch["resale"], "source": "manual resale estimate"}
    if not watch["query"]:
        return None
    payload = PriceHistory(path).recent_check(
        watch["query"], "ebay@www.ebay.com", basis="sold", condition=watch["condition"], max_age_min=30 * 1440
    )
    if not payload or payload["meta"].get("query_rewritten"):
        return None
    totals = []
    for row in payload["listings"]:
        if (
            row.get("sold")
            and not row.get("sponsored")
            and row.get("price_high") is None
            and row.get("currency") in {"USD", "$", "US $", "US$"}
            and row.get("price")
            and row["price"] > 0
        ):
            totals.append(row["price"] + (row.get("shipping") or 0))
    if len(totals) < 5:
        return None
    return {
        "amount": round(median(totals), 2),
        "source": "sold median with stated shipping",
        "count": len(totals),
        "observed_at": payload["seen_at"],
    }


def photo(url):
    return url if isinstance(url, str) and re.fullmatch(r"https://i\.ebayimg\.com/[a-zA-Z0-9_./~-]{1,500}", url) else ""


def evaluate(watch, rows, total, ref, cfg, *, sample=None):
    listings = []
    details = {}
    words = re.findall(r"\w+", watch["query"].casefold())
    excluded = [
        re.findall(r"\w+", phrase.casefold())
        for phrase in watch.get("exclude_phrases", "").split(",")
        if phrase.strip()
    ]
    for row in rows:
        country = (row.get("itemLocation") or {}).get("country", "")
        user = (row.get("seller") or {}).get("username", "")
        if watch.get("us_only") and country != "US":
            continue
        if watch.get("seller") and user.casefold() != watch["seller"].casefold():
            continue
        item = _listing(row)
        if not item:
            continue
        tokens = re.findall(r"\w+", item.title.casefold())
        if watch.get("all_words") and not set(words).issubset(tokens):
            continue
        title = " " + " ".join(tokens) + " "
        if any(" " + " ".join(phrase) + " " in title for phrase in excluded if phrase):
            continue
        listings.append(item)
        details[item.url] = {
            "seller_name": user,
            "country": country,
            "photo": photo((row.get("image") or {}).get("imageUrl")),
            "listed": row.get("itemCreationDate", ""),
        }
    # rank validates item URLs, prices and shipping. Only enrich offers with the same canonical ID.
    scan = rank(
        {**watch, "max_total": math.inf},
        "Browse API",
        listings,
        len(rows) - len(listings),
        {"total": total, "sampled": len(rows), "partial": total > len(rows)},
    )
    scan["max_total"] = watch["max_total"]
    info = {}
    for url, detail in details.items():
        match = re.search(r"/([0-9]+)/?(?:[?#]|$)", url)
        if match:
            info[match[1]] = detail
    scan["reference"] = ref
    scan["needs_reference"] = bool(not ref and (watch.get("discount_pct") or watch.get("min_profit")))
    for offer in scan["matches"]:
        offer.update(info[offer["item_id"]])
    if watch.get("bulk_quantity") and sample:
        # Include above-ceiling singles. Only the exact quantity quote can qualify.
        quote = scan["volume"] = sample(scan["matches"])
        if quote.get("verified"):
            single = next(o for o in scan["matches"] if o["item_id"] == quote["item_id"])
            scan["matches"].append({**single, **quote})
            scan["matches"].sort(key=lambda o: o["total"])
            scan["lowest_total"] = scan["matches"][0]["total"]
            scan["basis"] += " Volume totals are delivered per unit. Shipping and order_total cover the whole order."
    matches = []
    for offer in scan["matches"]:
        cost = offer["total"]
        qty = offer.get("quantity", 1)
        if watch["max_total"]:
            cap = cents(watch["max_total"]) * qty
            order = round(offer.get("order_total", cost) * 100)
            if order > cap or (watch.get("strict") and order == cap):
                continue
        if scan["needs_reference"]:
            continue
        if ref:
            target = ref["amount"]
            paid = round(offer.get("order_total", cost) * 100)
            discount = 100 * (cents(target) * qty - paid) / (cents(target) * qty)
            if watch.get("discount_pct") and discount < watch["discount_pct"]:
                continue
            offer.update(discount_pct=round(discount, 2), reference=ref)
            if watch.get("postage") is not None:
                estimate = net_proceeds(
                    sale_price=target,
                    costs=Costs(item_cost=((paid + qty - 1) // qty) / 100, shipping_cost=watch["postage"]),
                    schedule=schedule_from_config(cfg.get("fees")),
                )
                if watch.get("min_profit") and estimate["net"] < watch["min_profit"]:
                    continue
                offer.update(
                    profit=estimate["net"],
                    fees=estimate["fees"]["total"],
                    postage=watch["postage"],
                    fee_verified=not bool(estimate["caveat"]),
                )
        matches.append(offer)
    scan["matches"] = matches
    return scan


def desktop(count):
    """One local, content-free notification per batch. No untrusted text in AppleScript."""
    if sys.platform != "darwin":
        return False
    try:
        subprocess.run(
            [
                "/usr/bin/osascript",
                "-e",
                f'display notification "{int(count)} new deal alerts. Open eBay Deals in Merchant." with title "eBay Deals"',
            ],
            check=True,
            timeout=8,
            capture_output=True,
        )
        return True
    except (OSError, subprocess.SubprocessError):
        return False


class Monitor:
    """One monitor per plugin instance. Share manual reads and the scheduled scan."""

    def __init__(self, cfg, path, browse=None):
        self.cfg = cfg
        self._path = path
        self.browse = browse or Browse(cfg)
        self.volume = Volume(self.browse)
        try:
            raw = float(cfg.get("sourcing_minutes") or 0)
            self.minutes = int(raw) if raw.is_integer() else -1
        except (ValueError, TypeError):
            self.minutes = -1
        self.native = bool(self.minutes or (self.browse.enabled and not cfg.get("watch_cron")))
        self.running = False
        self.stopped = threading.Event()
        self.guard = threading.Lock()
        self.next_retry = 0.0
        self.registry = None
        self.encode = None

    def store(self):
        return Watches(self._path())

    def problem(self):
        if not self.browse.enabled:
            return "Enable Use Browse API to check sourcing watches."
        if self.cfg.get("domain", "www.ebay.com").lower() not in {"www.ebay.com", "ebay.com"}:
            return "Sourcing supports the US marketplace only."
        if self.minutes and not 5 <= self.minutes <= 1440:
            return "Set the sourcing interval to 5–1440 minutes or 0 to pause."
        return self.browse.setup_gap()

    def schedule(self, active):
        return dict(
            armed=bool(active and self.running and not self.problem()),
            interval_minutes=self.minutes,
            message=self.problem()
            or (
                "No active watches."
                if self.running and not active
                else "Native checks while Merchant runs."
                if self.running
                else "Automatic checks are off."
            ),
            desktop=self.cfg.get("deal_notifications") is True and sys.platform == "darwin",
        )

    def dashboard(self):
        store = self.store()
        states = store.state()
        saved = store.list()
        for w in saved:
            state = states.get(w["watch_id"], {})
            w.update(state)
            if state.get("attempted") and self.minutes and not w["paused"] and self.running:
                w["next_check"] = max(
                    state["attempted"] + self.minutes * 60, time.time() + self.next_retry - time.monotonic()
                )
        return dict(
            ok=True,
            watches=saved,
            schedule=self.schedule(any(not w["paused"] for w in saved)),
            **store.inbox(limit=500),
        )

    def check(self, watch_id=0, *, due=False):
        if problem := self.problem():
            return {"ok": False, "error": problem}
        if time.monotonic() < self.next_retry:
            return {"ok": False, "error": "Browse is temporarily unavailable. Checks will resume after the cooldown."}
        if not self.guard.acquire(blocking=False):
            return {"ok": False, "error": "A check is already running."}
        try:
            return self._scan(watch_id, due)
        finally:
            self.guard.release()

    def _scan(self, watch_id, due):
        store = self.store()
        watches = store.list(watch_id)
        checks = []
        count = 0
        for watch in watches:
            wid = watch["watch_id"]
            if self.stopped.is_set():
                break
            try:
                if watch["paused"] or not store.claim(
                    wid, self.minutes * 60 if due else 0, datetime.now(UTC).timestamp()
                ):
                    continue
                ref = reference(watch, self._path())
                rows, total = self.browse.newest(watch)
                result = evaluate(
                    watch,
                    rows,
                    total,
                    ref,
                    self.cfg,
                    sample=lambda offers, w=watch: self.volume.sample(store, w, offers),
                )
                if self.stopped.is_set():
                    break
                alerts = store.record(wid, result, native=True)
                count += len(alerts)
                checks.append(
                    dict(
                        watch_id=wid,
                        ok=True,
                        checked_at=result["checked_at"],
                        lowest_total=result["lowest_total"],
                        page=result["page"],
                        needs_reference=result["needs_reference"],
                        reference=ref,
                        volume=result.get("volume"),
                        match_count=len(result["matches"]),
                        alerts=alerts[:10],
                        alert_count=len(alerts),
                    )
                )
            except WatchChanged:
                continue
            except (
                BrowseError,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                ArithmeticError,
                OSError,
                sqlite3.Error,
            ) as exc:
                reason = str(exc) if isinstance(exc, BrowseError) else "Could not validate this watch or eBay response."
                if isinstance(exc, (OSError, sqlite3.Error)):
                    reason = "Local watch or price history storage unavailable. Will retry later."
                with contextlib.suppress(sqlite3.Error, OSError):
                    store.failed(wid, reason)
                checks.append(dict(watch_id=wid, ok=False, error=reason))
                if isinstance(exc, BrowseError) and ("rate limit" in reason or "denied" in reason):
                    self.next_retry = time.monotonic() + max(300, self.minutes * 60)
                    break
        if count and self.registry and not self.stopped.is_set():
            if hasattr(self.registry, "emit"):
                self.registry.emit("deals", {"count": count})
            if self.schedule(True)["desktop"]:
                self.registry.report_setup_gap(
                    "notifications",
                    None if desktop(count) else "Check macOS notification settings. Alerts are saved in eBay Deals.",
                )
        return dict(
            ok=all(r["ok"] for r in checks),
            checks=checks,
            new_alerts=count,
            paused=[w["watch_id"] for w in watches if w["paused"]],
            skipped=[
                w["watch_id"]
                for w in watches
                if not w["paused"] and w["watch_id"] not in {r["watch_id"] for r in checks}
            ],
        )

    def manage(self, action, watch_id=0, alert_id=0, *, bulk_quantity=None, item_id="", **options):
        store = self.store()
        if action == "quote":
            if problem := self.problem():
                raise ValueError(problem)
            if not self.guard.acquire(blocking=False):
                raise ValueError("A check is already running.")
            try:
                return dict(ok=True, volume=self.volume.inspect(store, item_id, quantity(bulk_quantity)))
            except BrowseError as exc:
                raise ValueError(str(exc)) from None
            finally:
                self.guard.release()
        if action == "check":
            return self.check(watch_id)
        if action == "alerts":
            return dict(ok=True, **store.inbox(watch_id, 10, alert_id))
        if action == "read":
            return dict(ok=True, marked=store.mark_read(alert_id, watch_id))
        if action == "history":
            if watch_id <= 0:
                raise ValueError("History requires a watch_id.")
            return dict(ok=True, readings=store.readings(watch_id))
        if action == "save":
            if bulk_quantity is not None and bulk_quantity != 0:
                quantity(bulk_quantity)
            watch_id = store.save(filters(**options))
            if bulk_quantity is not None:
                store.set_volume(watch_id, bulk_quantity)
        elif action == "volume":
            store.set_volume(watch_id, bulk_quantity)
        elif action in {"pause", "resume", "remove"}:
            store.change(watch_id, action)
        elif action != "list":
            raise ValueError("Choose save, volume, quote, list, check, alerts, read, history, pause, resume or remove.")
        saved = store.list()
        states = store.state()
        for w in saved:
            state = states.get(w["watch_id"], {})
            w["error"] = state.get("error")
            w["needs_reference"] = (state.get("snapshot") or {}).get("needs_reference", False)
        return dict(
            ok=True,
            watch_id=watch_id,
            watches=[w for w in saved if action != "list" or not watch_id or w["watch_id"] == watch_id],
            schedule=self.schedule(any(not w["paused"] for w in saved)),
        )

    def _poll_once(self):
        result = self.check(due=True)
        # A successful check cannot clear a different watch's unresolved failure.
        # Include an immediate storage failure even if the database could not record it.
        errors = [r["error"] for r in result.get("checks", []) if not r["ok"]]
        return errors[0] if errors else self.store().active_error()

    def register(self, registry):
        self.registry = registry
        if hasattr(registry, "register_work_provider"):

            def unread():
                n = self.store().inbox(limit=0)["unread"]
                return (
                    [
                        dict(
                            id="ebay-deals",
                            title=f"{n} unread eBay deal alerts",
                            state="new",
                            hint="Use ebay_watch alerts when asked. Never buy or bid.",
                        )
                    ]
                    if n
                    else []
                )

            registry.register_work_provider("deals", unread, label="eBay Deals")
        if not self.minutes or not hasattr(registry, "register_surface"):
            return
        if reason := self.problem():
            registry.report_setup_gap("sourcing", reason)
            return
        stop = asyncio.Event()

        def shutdown():
            self.stopped.set()
            self.running = False
            stop.set()

        async def poll():
            self.running = True
            try:
                while not stop.is_set():
                    try:
                        issue = await asyncio.to_thread(self._poll_once)
                        if not self.stopped.is_set():
                            registry.report_setup_gap("sourcing", issue)
                    except Exception:
                        registry.report_setup_gap(
                            "sourcing", "Could not check eBay Deals. Check storage and API access."
                        )
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), timeout=30)
            finally:
                self.running = False

        registry.register_surface(lambda: asyncio.create_task(poll()), stop=shutdown, name="ebay-sourcing")
