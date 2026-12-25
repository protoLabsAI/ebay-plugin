"""Prepare listing copy and rank Buy It Now offers without changing a marketplace."""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from urllib.parse import urlsplit

from .fees import Costs, net_proceeds, schedule_from_config


def cents(value: float, *, positive=False) -> int:
    if not math.isfinite(value) or not 0 <= value < 1e9 or (positive and not value):
        raise ValueError("Use a positive dollar amount." if positive else "Use a non-negative dollar amount.")
    amount = round(value * 100)
    if amount / 100 != value:
        raise ValueError("Use at most two decimal places for USD.")
    return amount


def listing(
    cfg,
    *,
    sku,
    title,
    condition,
    contents,
    specifics,
    price,
    price_basis,
    quantity,
    category,
    shipping_charged,
    shipping_cost,
    item_cost,
):
    title = " ".join(title.split())
    condition = " ".join(condition.split())
    if not title or len(title) > 80:
        raise ValueError(f"Use a title of 1–80 characters (received {len(title)}).")
    if not condition or not contents.strip() or quantity < 1:
        raise ValueError("Confirm condition, included contents and positive quantity before drafting.")
    if not price_basis.strip():
        raise ValueError("Give the price a basis and date, such as the operator's dated target.")
    description = contents.strip()
    # Inventory copy can already start with a more specific condition, e.g. New in box.
    if not re.match(r"Condition:\s*" + re.escape(condition.strip()) + r"(?=\W|$)", description, re.I):
        description = f"Condition: {condition}\n\n{description}"
    if len(description) > 4000:
        raise ValueError("Keep the description including condition within 4000 characters for Inventory.")
    if re.search(r"<\s*/?\s*[a-zA-Z][^>]*>", title + description):
        raise ValueError("Use plain text without HTML.")
    cents(price, positive=True)
    for cost in [shipping_charged, shipping_cost, item_cost]:
        if cost is not None:
            cents(cost)
    draft = {
        "title": title,
        "description": description,
        "sku": sku.strip(),
        "quantity": quantity,
        "category": category.strip(),
        "item_specifics": specifics or {},
        "price": price,
        "shipping_charged": shipping_charged,
        "currency": "USD",
        "format": "Buy It Now",
    }
    review = ["Check photos, package weight and dimensions, shipping service, handling and returns on eBay."]
    for key, label in [("category", "category"), ("item_specifics", "required item specifics")]:
        if not draft[key]:
            review.append(f"Choose {label}.")
    result = {
        "ok": True,
        "published": False,
        "draft": draft,
        "price_basis": price_basis.strip(),
        "review": review,
        "seller_url": "https://www.ebay.com/sl/sell",
    }
    if shipping_charged is not None:
        result["buyer_total_before_tax"] = (cents(price) + cents(shipping_charged)) / 100
    else:
        review.append("Confirm shipping charged to buyer. Enter 0 for free shipping.")
    if None not in (shipping_cost, item_cost, shipping_charged):
        result["estimate_per_unit_before_tax"] = net_proceeds(
            sale_price=price,
            shipping_charged=shipping_charged,
            schedule=schedule_from_config(cfg.get("fees")),
            costs=Costs(item_cost=item_cost, shipping_cost=shipping_cost),
        )
    else:
        review.append("Confirm unit cost, postage and shipping charged before estimating profit.")
    return result


def criteria(query, max_total, condition):
    query = " ".join(query.split())
    condition = condition.strip().lower()
    if not 1 <= len(query) <= 100 or "*" in query:
        raise ValueError("Use 1–100 search characters without wildcards.")
    if condition not in {"any", "new", "used"}:
        raise ValueError("Condition must be any, new or used.")
    return {"query": query, "condition": condition, "max_total": cents(max_total, positive=True) / 100}


def rank(search, source, rows, dropped, meta):
    best = {}
    for row in rows:
        url = urlsplit(row.url)
        match = re.fullmatch(r"/itm/(?:[^/]+/)?([0-9]+)/?", url.path)
        if (
            not match
            or url.scheme != "https"
            or url.netloc.lower() not in {"www.ebay.com", "ebay.com"}
            or not row.title
            or row.sold
            or row.sponsored
            or row.price_high is not None
            or row.currency.replace(" ", "") not in {"$", "US$", "USD", "USD$"}
            or row.price is None
            or row.shipping is None
        ):
            continue
        try:
            total = (cents(row.price, positive=True) + cents(row.shipping)) / 100
        except ValueError:
            continue
        item = match[1]
        if item not in best or total < best[item]["total"]:
            best[item] = {
                "item_id": item,
                "title": row.title[:180],
                "condition": row.condition,
                **{k: getattr(row, k) for k in ("category_id", "condition_id", "country") if getattr(row, k, "")},
                "price": row.price,
                "shipping": row.shipping,
                "total": total,
                "url": f"https://www.ebay.com/itm/{item}",
            }
    offers = sorted(best.values(), key=lambda offer: (offer["total"], offer["item_id"]))
    return {
        "ok": True,
        **search,
        "checked_at": datetime.now(UTC).isoformat(),
        "source": source,
        "basis": "US Buy It Now asks plus stated shipping, USD before tax. Verify variant and delivery at checkout.",
        "page": meta,
        "excluded_or_duplicate": dropped + len(rows) - len(best),
        "comparable": len(offers),
        "lowest_total": offers[0]["total"] if offers else None,
        "matches": [o for o in offers if o["total"] <= search["max_total"]],
    }
