"""Read eBay's public US quantity tiers. Teasers only affect sampling order."""

from __future__ import annotations

import re
import time
from urllib.parse import urlsplit

from .browse import BrowseError, _listing, _usd
from .merchant import cents

ITEM_JS = r"""(()=>{
 const one=s=>document.querySelector(s);
 const price=one(".x-price-primary");
 const tiers=[...document.querySelectorAll(".x-volume-pricing__pill > *")]
   .filter(b=>!b.disabled && b.getAttribute("aria-disabled")!=="true")
   .map(b=>b.innerText.trim().slice(0,150)).slice(0,6);
 return {url:location.href,wall:!price && /verify your identity|security measure|checking your browser|captcha|error page|sign in to your account/i.test(document.title) || location.hostname==="signin.ebay.com",canonical:one("link[rel=canonical]")?.href,
    store:one(".x-sellercard-atf a[href*='/str/']")?.pathname,
    price:price?.innerText?.trim(),qty:one(".x-quantity")?.innerText?.slice(0,120),tiers};
})()"""

STORE_JS = r"""(()=>{
 const cards=[...document.querySelectorAll("article.str-item-card")];
 const offers={};
 for(const card of cards.slice(0,100)){
   const id=card.querySelector("a[href*='/itm/']")?.pathname?.match(/^\/itm\/(\d+)\/?$/)?.[1];
   const ad=card.innerText.match(/Save up to (\d{1,2})% when you buy more/i);
   if(id && ad)offers[id]=Number(ad[1]);
 }
 return {url:location.href,wall:!cards.length && /verify your identity|security measure|checking your browser|captcha|error page|sign in to your account/i.test(document.title) || location.hostname==="signin.ebay.com",offers,loaded:cards.length>0};
})()"""


def quantity(value):
    if type(value) is not int or value not in (2, 3, 4):
        raise ValueError("Choose a volume quantity of 2, 3 or 4.")
    return value


def _item(url, item):
    u = urlsplit(url or "")
    return (
        u.scheme == "https" and u.netloc == "www.ebay.com" and re.fullmatch(r"/itm/(?:[^/]+/)?" + item + r"/?", u.path)
    )


def _price(text):
    match = re.fullmatch(r"(?:US\s*)?\$([0-9]+(?:,[0-9]{3})*\.\d\d)(?:\s*/ea)?(?:\s*or Best Offer)?", text or "")
    return cents(float(match[1].replace(",", "")), positive=True) if match else None


def tier(page, qty, base):
    """Accept only a displayed exact per-unit USD tier, with a matching Buy 1 price."""
    tiers = {}
    for text in page.get("tiers", []):
        match = re.match(r"^(?:Buy\s+)?([1-4])(?:\s+or more)?(?:\s+for)?\s*(\$[\d,]+\.\d\d/ea)(?:\s|$)", text, re.I)
        if match:
            n = int(match[1])
            if n in tiers:
                return None
            tiers[n] = _price(match[2])
    if tiers.get(1) == base and 0 < (tiers.get(qty) or 0) < base:
        return tiers[qty]
    return None


def _stock(data, qty):
    limit = data.get("quantityLimitPerBuyer", qty)
    if type(limit) is not int or limit < qty:
        return False
    for a in data.get("estimatedAvailabilities", []):
        if a.get("estimatedAvailabilityStatus") != "IN_STOCK" or "SHIP_TO_HOME" not in a.get("deliveryOptions", []):
            continue
        available = a.get("estimatedRemainingQuantity")
        if type(available) is int and available >= qty:
            return True
    return False


class Volume:
    def __init__(self, browse):
        self.browse = browse
        self.read = None
        self.retry = 0

    def _page(self, url, script):
        if not self.read or time.monotonic() < self.retry:
            raise ValueError("Volume browser unavailable.")
        try:
            page = self.read(url, script)
        except Exception:
            # A failed supplemental storefront must not silence other watches.
            if script == ITEM_JS:
                self.retry = time.monotonic() + 1800
            raise ValueError("Hidden check unavailable. Verify the eBay browser profile is running.") from None
        if page.get("wall"):
            self.retry = time.monotonic() + 1800
            raise ValueError("eBay browser access interrupted. Volume checks paused for 30 minutes.")
        if not (page.get("price") if script == ITEM_JS else page.get("loaded")):
            raise ValueError("Missing listing or storefront content.")
        return page

    def inspect(self, store, item, qty, expected=None):
        quantity(qty)
        if not re.fullmatch("[0-9]{1,18}", item):
            raise ValueError("Supply the numeric eBay item ID.")
        data = self.browse.quantity_detail(item, qty)
        result = dict(item_id=item, quantity=qty, verified=False, url="https://www.ebay.com/itm/" + item)
        listing = _listing(data)
        seller = (data.get("seller") or {}).get("username", "").casefold()
        if (
            data.get("itemId") != f"v1|{item}|0"
            or not seller
            or not listing
            or not listing.price
            or data.get("warnings")
            or data.get("itemGroupHref")
            or data.get("primaryItemGroup")
            or data.get("listingMarketplaceId") != "EBAY_US"
            or (
                expected
                and (
                    listing.price != expected["price"]
                    or listing.title[:180] != expected["title"]
                    or seller != expected["seller_name"].casefold()
                    or (data.get("itemLocation") or {}).get("country") != expected["country"]
                )
            )
        ):
            return dict(result, status="Listing unavailable, changed or ambiguous.")
        base = cents(listing.price, positive=True)
        result.update(single_price=listing.price, stock_ok=_stock(data, qty))
        if expected and not result["stock_ok"]:
            return dict(result, status="Insufficient or unconfirmed shippable stock.")
        page = self._page(result["url"], ITEM_JS)
        if not _item(page["url"], item) or not _item(page.get("canonical"), item) or _price(page["price"]) != base:
            return dict(result, status="Listing identity or base price changed.")
        unit = tier(page, qty, base)
        # Discover other advertised items on this seller's storefront. No price
        # or discount is ever transferred from a card or from another listing.
        path = page.get("store") or ""
        if re.fullmatch(r"/str/[a-zA-Z0-9_-]{1,100}", path) and (not expected or store.store_due(seller)):
            try:
                front = self._page("https://www.ebay.com" + path + "?_pgn=1", STORE_JS)
                u = urlsplit(front["url"])
                if u.scheme == "https" and u.netloc == "www.ebay.com" and u.path == path:
                    hints = front["offers"]
                    store.remember(seller, hints)
                    if item in hints:
                        result["advertised_up_to_pct"] = hints[item]
            except ValueError:
                result["store_warning"] = "Storefront unavailable."
        note = page.get("qty") or ""
        number = re.search(r"([0-9,]+) available", note, re.I)
        if (
            not result["stock_ok"]
            or re.search(r"last one|out of stock|sold out", note, re.I)
            or (number and int(number[1].replace(",", "")) < qty)
        ):
            result["stock_ok"] = False
            return dict(result, status="Insufficient or unconfirmed shippable stock.")
        if not unit:
            return dict(result, status="No exact lower price confirmed for this quantity.")
        store.remember(seller, None)
        costs = [
            _usd(o.get("shippingCost"))
            for o in data.get("shippingOptions", [])
            if o.get("quantityUsedForEstimate") == qty and "pickup" not in str(o.get("shippingServiceCode", "")).lower()
        ]
        delivery = min((c for c in costs if c is not None), default=None)
        if delivery is None or delivery + unit * qty / 100 >= 1e9:
            return dict(result, status="No shipping estimate for this quantity.")
        order = unit * qty + cents(delivery)
        return dict(
            result,
            status="Exact listing tier and quantity shipping before tax.",
            verified=True,
            price=unit / 100,
            shipping=delivery,
            order_total=order / 100,
            total=round(order / qty / 100, 4),
            item_savings=(base - unit) * qty / 100,
            volume_pct=round(100 * (base - unit) / base, 2),
        )

    def sample(self, store, watch, offers):
        qty = watch["bulk_quantity"]
        out = {"quantity": qty, "checked": 0, "candidates": len(offers)}
        if not offers:
            return dict(out, status="No eligible listings.")
        if time.monotonic() < self.retry:
            return dict(out, status="Browser unavailable. Volume checks paused for up to 30 minutes.")
        failed = 0
        for offer in store.candidates(watch["watch_id"], offers):
            # Rotate past stale and unreadable listings as well as successful checks.
            store.sampled(watch["watch_id"], offer["item_id"])
            out["checked"] += 1
            try:
                result = self.inspect(store, offer["item_id"], qty, offer)
            except (BrowseError, ValueError, TypeError, KeyError, AttributeError, ArithmeticError) as exc:
                if isinstance(exc, BrowseError) and ("rate limit" in str(exc) or "denied" in str(exc)):
                    self.retry = time.monotonic() + 1800
                failed += 1
                out["status"] = "Volume check unavailable. Verify eBay access and browser."
                if time.monotonic() < self.retry:
                    break
                continue
            out = {"candidates": len(offers), "checked": out["checked"], **result}
            if result.get("stock_ok") or "advertised_up_to_pct" in result or time.monotonic() < self.retry:
                break
        if failed:
            out["failed"] = failed
        out.setdefault("verified", False)
        out.setdefault("status", "Waiting for next volume sample.")
        return out
