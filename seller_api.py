"""Read-only US seller calls. Only explicitly selected, buyer-free fields leave this module."""

from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation

import httpx

from .drafts import SellerError

_TRADING = "https://api.ebay.com/ws/api.dll"
_FINANCES = "https://apiz.ebay.com/sell/finances/v1/transaction"
_ORDER = "OrderArray.Order."
_LINE = _ORDER + "TransactionArray.Transaction."
_ITEM = "ActiveList.ItemArray.Item."
_MAX_PAGES = 100


def _iso(t):
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _timestamp(text):
    value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        raise ValueError("Missing timezone")
    return value.astimezone(UTC).isoformat()


def _money(value):
    amount = Decimal(value)
    if not amount.is_finite() or abs(amount) > 10**10 or amount != amount.quantize(Decimal(".01")):
        raise ValueError("Invalid amount")
    return int(amount * 100)


def _usd(node):
    if node is None or node.get("currencyID") != "USD":
        raise SellerError("Missing amount or non-USD sales. The US seller view only combines USD.")
    return _money(node.text)


def _required(node, key):
    value = node.findtext(key)
    if not value:
        raise SellerError(f"Missing {key} in seller response. The previous snapshot was kept.")
    return value


def _token(client, cfg):
    token = str(cfg.get("seller_token") or "").strip()
    if not token:
        raise SellerError("Connect your seller account in eBay Merchant settings.")
    if not cfg.get("seller_refresh"):
        return token
    if not cfg.get("client_id") or not cfg.get("client_secret"):
        raise SellerError("Configure App ID and Cert ID for seller refresh.")
    # Omit scope to retain the exact grant, including Trading and optional Finances.
    response = client.post(
        "https://api.ebay.com/identity/v1/oauth2/token",
        auth=(cfg["client_id"], cfg["client_secret"]),
        data={"grant_type": "refresh_token", "refresh_token": token},
    )
    if not response.is_success or not (access := response.json().get("access_token")):
        raise SellerError("Seller authorization failed. Reconnect the production eBay account.")
    return access


def _call(client, token, method, body, fields):
    selectors = "".join(f"<OutputSelector>{f}</OutputSelector>" for f in fields)
    # eBay needs the declaration even for small requests (GetUser, GetStore).
    request = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<{method}Request xmlns="urn:ebay:apis:eBLBaseComponents">{body}{selectors}</{method}Request>'
    )
    response = client.post(
        _TRADING,
        content=request,
        headers={
            "Content-Type": "text/xml",
            "X-EBAY-API-IAF-TOKEN": token,
            "X-EBAY-API-CALL-NAME": method,
            "X-EBAY-API-COMPATIBILITY-LEVEL": "1455",
            "X-EBAY-API-SITEID": "0",
        },
    )
    response.raise_for_status()
    result = ET.fromstring(response.content)
    for el in result.iter():
        el.tag = el.tag.split("}")[-1]
    if result.tag != method + "Response" or result.findtext("Ack") not in ("Success", "Warning"):
        code = result.findtext("Errors/ErrorCode", "")
        raise SellerError(f"eBay {method} failed (code {code if code.isdigit() else 'unknown'}). Check seller access.")
    return result


def _pages(client, token, *, orders=False, period=""):
    rows = []
    expected = None
    for page in range(1, _MAX_PAGES + 1):
        paging = f"<Pagination><EntriesPerPage>100</EntriesPerPage><PageNumber>{page}</PageNumber></Pagination>"
        if orders:
            result = _call(
                client,
                token,
                "GetOrders",
                period + "<OrderRole>Seller</OrderRole><OrderStatus>All</OrderStatus>" + paging,
                [
                    "PaginationResult",
                    "HasMoreOrders",
                    *[
                        _ORDER + k
                        for k in (
                            "OrderID",
                            "SellerUserID",
                            "CreatedTime",
                            "OrderStatus",
                            "CancelStatus",
                            "PaidTime",
                            "ShippedTime",
                            "MonetaryDetails.Refunds.Refund.RefundStatus",
                        )
                    ],
                    *[
                        _LINE + k
                        for k in (
                            "OrderLineItemID",
                            "TransactionPrice",
                            "QuantityPurchased",
                            "Status.ReturnStatus",
                            "ShippedTime",
                            "Item.ItemID",
                            "Item.Title",
                            "Item.SKU",
                            "Variation.SKU",
                        )
                    ],
                ],
            )
            batch = result.findall("OrderArray/Order")
        else:
            root = _call(
                client,
                token,
                "GetMyeBaySelling",
                "<ActiveList><Include>true</Include>" + paging + "</ActiveList>",
                [
                    "ActiveList.PaginationResult",
                    *[
                        _ITEM + k
                        for k in (
                            "ItemID",
                            "Title",
                            "SKU",
                            "QuantityAvailable",
                            "SellingStatus.CurrentPrice",
                            "ListingDetails.StartTime",
                            "ListingType",
                            "Variations.Variation.SKU",
                        )
                    ],
                ],
            )
            result = root.find("ActiveList")
            if result is None:
                raise SellerError("Missing eBay active list. Try again later.")
            batch = result.findall("ItemArray/Item")
        total = int(_required(result, "PaginationResult/TotalNumberOfEntries"))
        pages = int(_required(result, "PaginationResult/TotalNumberOfPages"))
        if expected is None:
            expected = (total, pages)
        if expected != (total, pages) or (not batch and total):
            break
        rows.extend(batch)
        if page >= pages:
            if len(rows) == total and result.findtext("HasMoreOrders") != "true":
                return rows
            break
    raise SellerError("Incomplete or changing eBay pagination. The previous snapshot was kept.")


def _listing(node):
    item_id = _required(node, "ItemID")
    if not item_id.isdigit():
        raise ValueError("item ID")
    variants = [v.text for v in node.findall("Variations/Variation/SKU") if v.text]
    started = _required(node, "ListingDetails/StartTime")
    started = _timestamp(started)
    return dict(
        item_id=item_id,
        title=_required(node, "Title"),
        sku=node.findtext("SKU", ""),
        variant_skus=variants,
        price_cents=_usd(node.find("SellingStatus/CurrentPrice")),
        available=int(_required(node, "QuantityAvailable")),
        started=started,
        format=node.findtext("ListingType", ""),
        url=f"https://www.ebay.com/itm/{item_id}",
    )


def _sales(orders, seller):
    seen = set()
    for order in orders:
        if _required(order, "SellerUserID").casefold() != seller.casefold():
            raise SellerError("Seller identity mismatch. No account data saved.")
        oid = _required(order, "OrderID")
        created = _required(order, "CreatedTime")
        created = _timestamp(created)
        paid = bool(order.findtext("PaidTime"))
        status = _required(order, "OrderStatus")
        cancel = order.findtext("CancelStatus")
        clean = paid and status == "Completed" and cancel in (None, "NotApplicable")
        transactions = order.findall("TransactionArray/Transaction")
        if not transactions:
            raise SellerError("eBay returned an incomplete order.")
        for t in transactions:
            key = _required(t, "OrderLineItemID")
            if key in seen:
                raise SellerError("Duplicate order line during sync. Try again.")
            seen.add(key)
            returned = t.findtext("Status/ReturnStatus") not in (None, "NotApplicable")
            # A partial refund cannot be allocated to individual units from these fields.
            # Exclude the entire order conservatively, except failed refund attempts.
            refunded = any(
                refund.findtext("RefundStatus") != "FAILED"
                for refund in order.findall("MonetaryDetails/Refunds/Refund")
            )
            quantity = int(_required(t, "QuantityPurchased"))
            if quantity <= 0:
                raise ValueError("Invalid quantity")
            yield dict(
                order_id=oid,
                line_id=key,
                item_id=_required(t, "Item/ItemID"),
                title=_required(t, "Item/Title"),
                sku=t.findtext("Variation/SKU") or t.findtext("Item/SKU", ""),
                quantity=quantity,
                unit_cents=_usd(t.find("TransactionPrice")),
                created=created,
                paid=paid,
                shipped=bool(t.findtext("ShippedTime") or order.findtext("ShippedTime")),
                status=status,
                cancellation=cancel,
                return_flag=returned,
                refund_flag=refunded,
                comparable=clean and not returned and not refunded,
            )


def _finances(client, token, start, end):
    rows = {}
    expected = None
    for page in range(_MAX_PAGES):
        r = client.get(
            _FINANCES,
            params={"limit": 200, "offset": page * 200, "filter": f"transactionDate:[{start}..{end}]"},
            headers={"Authorization": "Bearer " + token, "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"},
        )
        if r.status_code in (401, 403):
            raise SellerError("Seller consent does not include Finances.")
        r.raise_for_status()
        data = r.json()
        total = int(data["total"])
        if expected is None:
            expected = total
        if total != expected:
            break
        for tx in data.get("transactions", []):
            amount = tx["amount"]
            if amount["currency"] != "USD" or tx["bookingEntry"] not in ("DEBIT", "CREDIT"):
                raise SellerError("Unsupported currency or transaction direction.")
            date = tx["transactionDate"]
            date = _timestamp(date)
            fee = tx.get("totalFeeAmount")
            if fee and fee["currency"] != "USD":
                raise SellerError("Non-USD fee.")
            rows[tx["transactionId"]] = dict(
                date=date,
                kind=tx["transactionType"],
                status=tx["transactionStatus"],
                cents=abs(_money(amount["value"])) * (1 if tx["bookingEntry"] == "CREDIT" else -1),
                fee_cents=_money(fee["value"]) if fee else None,
            )
        if page + 1 >= math.ceil(total / 200):
            if len(rows) == total:
                return list(rows.values())
            break
    raise SellerError("Incomplete eBay Finances results.")


INVALID = (
    httpx.HTTPError,
    ET.ParseError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    InvalidOperation,
    OverflowError,
)


def fetch(cfg, now):
    """Fetch one consistent seller snapshot. No browser, buyer records or external writes."""
    end = _iso(now)
    start = _iso(now - timedelta(days=90) + timedelta(minutes=5))
    period = f"<CreateTimeFrom>{start}</CreateTimeFrom><CreateTimeTo>{end}</CreateTimeTo>"
    with httpx.Client(timeout=20, follow_redirects=False, trust_env=False) as client:
        token = _token(client, cfg)
        user = _call(
            client,
            token,
            "GetUser",
            "",
            [
                "User.UserID",
                "User.SellerInfo.StoreOwner",
                "User.SellerInfo.StoreURL",
                "User.FeedbackScore",
                "User.PositiveFeedbackPercent",
            ],
        )
        seller = _required(user, "User/UserID")
        profile = dict(
            username=seller,
            feedback=user.findtext("User/FeedbackScore"),
            positive_percent=user.findtext("User/PositiveFeedbackPercent"),
            store_subscription=user.findtext("User/SellerInfo/StoreOwner") == "true",
        )
        if profile["store_subscription"]:
            profile["store_url"] = user.findtext("User/SellerInfo/StoreURL")
        active = [_listing(n) for n in _pages(client, token)]
        if len({x["item_id"] for x in active}) != len(active):
            raise SellerError("Duplicate listing during sync. Try again.")
        orders = _pages(client, token, orders=True, period=period)
        lines = list(_sales(orders, seller))
        result = dict(seller=profile, as_of=end, history_from=start, listings=active, sales=lines)
        try:
            result["transactions"] = _finances(client, token, start, end)
        except SellerError as exc:
            result["finance_error"] = str(exc)
        except INVALID:
            result["finance_error"] = "Could not refresh eBay Finances. Totals unavailable."
        return result
