"""Optional application-only Browse client. Credentials never cross the tool boundary."""

from __future__ import annotations

import re
import threading
import time
from urllib.parse import quote

import httpx

from .extract import Listing

_API = "https://api.ebay.com"
_SCOPE = "https://api.ebay.com/oauth/api_scope"


class BrowseError(RuntimeError):
    kind = "browse"


def _payload(response: httpx.Response) -> dict:
    if response.status_code == 429:
        raise BrowseError("eBay API rate limit reached. Wait before checking again.")
    if response.status_code in (401, 403):
        raise BrowseError("eBay denied access. Check the production App ID, Cert ID and Browse API access in Settings.")
    if response.is_success:
        try:
            data = response.json()
        except ValueError:
            data = None
        if isinstance(data, dict) and not data.get("errors"):
            return data
    # Never echo raw response bodies, headers or exceptions into the model.
    raise BrowseError(f"eBay API request failed (HTTP {response.status_code}).")


def _usd(amount):
    if isinstance(amount, dict) and amount.get("currency") == "USD":
        value = str(amount.get("value", ""))
        if re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,2})?", value):
            return float(value)
    return None


def _listing(row: dict) -> Listing | None:
    options = row.get("buyingOptions") or []
    if (
        "FIXED_PRICE" not in options
        or "AUCTION" in options
        or row.get("itemGroupHref")
        or row.get("itemGroupType")
        or row.get("currentBidPrice")
    ):
        return None
    shipping = [_usd(o.get("shippingCost")) for o in row.get("shippingOptions") or [] if isinstance(o, dict)]
    leaves = row.get("leafCategoryIds")
    leaf = leaves[0] if isinstance(leaves, list) and len(leaves) == 1 else ""
    condition_id = row.get("conditionId")
    location = row.get("itemLocation")
    country = location.get("country") if isinstance(location, dict) else None
    return Listing(
        category_id=leaf if isinstance(leaf, str) and re.fullmatch("[1-9][0-9]{0,9}", leaf) else "",
        condition_id=condition_id
        if isinstance(condition_id, str) and re.fullmatch("[1-9][0-9]{0,9}", condition_id)
        else "",
        country=country if isinstance(country, str) and re.fullmatch("[A-Z]{2}", country) else "",
        title=str(row.get("title") or "").strip(),
        url=str(row.get("itemWebUrl") or ""),
        price=_usd(row.get("price")),
        price_high=None,
        currency="USD",
        shipping=min((cost for cost in shipping if cost is not None), default=None),
        condition=str(row.get("condition") or ""),
        sold_date="",
        sold=False,
    )


class Browse:
    def __init__(self, cfg):
        self._client_id = str(cfg.get("client_id") or "").strip()
        self._secret = str(cfg.get("client_secret") or "").strip()
        self._zip = str(cfg.get("delivery_zip") or "").strip()
        self.enabled = cfg.get("use_browse") is True
        self._lock = threading.Lock()
        self._token = ""
        self._expires = 0.0

    def setup_gap(self):
        if self.enabled and not (self._client_id and self._secret):
            return "Set both eBay production App ID and Cert ID for Browse, or disable Browse for browser searches."
        if self.enabled and self._zip and not re.fullmatch("[0-9]{5}", self._zip):
            return "Use a five-digit US delivery ZIP for eBay Browse."
        return None

    def access_token(self, client):
        with self._lock:
            if time.monotonic() >= self._expires:
                data = _payload(
                    client.post(
                        "/identity/v1/oauth2/token",
                        auth=(self._client_id, self._secret),
                        data={"grant_type": "client_credentials", "scope": _SCOPE},
                    )
                )
                token, ttl = data.get("access_token"), data.get("expires_in")
                if not isinstance(token, str) or not token or not isinstance(ttl, int) or ttl <= 0:
                    raise BrowseError("eBay returned an invalid application token response.")
                self._token = token
                self._expires = time.monotonic() + ttl - 60
            return self._token

    def search(self, query, condition, limit):
        rows, total = self._search({"query": query, "condition": condition}, "price", min(200, limit))
        listings = [item for row in rows if (item := _listing(row))]
        return listings, len(rows) - len(listings), {"total": total}

    def newest(self, watch):
        """Read the newest US-site fixed-price results, preserving seller, photo and location."""
        return self._search(watch, "newlyListed", 200)

    def _search(self, watch, sort, limit):
        if gap := self.setup_gap():
            raise BrowseError(gap)
        headers = {"X-EBAY-C-MARKETPLACE-ID": "EBAY_US"}
        filters = ["buyingOptions:{FIXED_PRICE}"]
        if watch.get("seller"):
            filters.append("sellers:{" + watch["seller"] + "}")
        if watch.get("us_only"):
            filters.append("itemLocationCountry:US")
        if watch["condition"] != "any":
            filters.append("conditions:{" + watch["condition"].upper() + "}")
        if self._zip:
            headers["X-EBAY-C-ENDUSERCTX"] = "contextualLocation=" + quote("country=US,zip=" + self._zip, safe="")
            filters.extend(["deliveryCountry:US", "deliveryPostalCode:" + self._zip])
        params = {"limit": limit, "sort": sort, "filter": ",".join(filters)}
        if watch["query"]:
            params["q"] = watch["query"]
        else:
            # Browse requires a category or keyword even when a seller is specified.
            params["category_ids"] = "0"
        try:
            with httpx.Client(base_url=_API, timeout=12, follow_redirects=False) as client:
                token = self.access_token(client)
                headers["Authorization"] = "Bearer " + token
                response = client.get("/buy/browse/v1/item_summary/search", params=params, headers=headers)
                if response.status_code == 401:
                    with self._lock:
                        if self._token == token:
                            self._expires = 0
                data = _payload(response)
        except httpx.HTTPError:
            raise BrowseError("Could not reach the eBay API. Check connectivity and retry later.") from None
        rows = data.get("itemSummaries", [] if data.get("total") == 0 else None)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise BrowseError("eBay returned an unreadable search response.")
        if data.get("warnings") or data.get("autoCorrections"):
            raise BrowseError("eBay returned a warning or changed the search. Verify the query and filters.")
        total = data.get("total", len(rows))
        if not isinstance(total, int) or total < len(rows) or (total and not rows):
            raise BrowseError("Incomplete response from eBay Browse.")
        return rows, total

    def quantity_detail(self, item, quantity):
        """Shipping estimates only. Never infer a volume price from this response."""
        if not re.fullmatch(r"[0-9]{1,18}", item) or quantity not in (2, 3, 4):
            raise ValueError("Supply a numeric eBay item ID and a quantity of 2, 3 or 4.")
        headers = {"X-EBAY-C-MARKETPLACE-ID": "EBAY_US"}
        if self._zip:
            headers["X-EBAY-C-ENDUSERCTX"] = "contextualLocation=" + quote("country=US,zip=" + self._zip, safe="")
        try:
            with httpx.Client(base_url=_API, timeout=10, follow_redirects=False) as client:
                headers["Authorization"] = "Bearer " + self.access_token(client)
                response = client.get(
                    "/buy/browse/v1/item/get_item_by_legacy_id",
                    params={"legacy_item_id": item, "quantity_for_shipping_estimate": quantity},
                    headers=headers,
                )
                if response.status_code == 404:
                    return {}
                return _payload(response)
        except httpx.HTTPError:
            raise BrowseError("Could not check quantity shipping on eBay.") from None
