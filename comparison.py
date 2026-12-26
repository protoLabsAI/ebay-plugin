"""Compare US fixed-price asks across multiple searches without copying seller images."""

import re

from . import browse, merchant


def key(s):
    return " ".join(s.split()).casefold()


def competition(cfg, request, active):
    client = browse.Browse(cfg)
    if not client.enabled:
        raise ValueError("Browse is disabled.")
    queries = list(dict.fromkeys(key(q) for q in request["queries"]))
    if not 2 <= len(queries) <= 3:
        raise ValueError("Use two or three distinct phrases, such as the box name and exact kit name.")
    terms = [key(t) for t in request["title_terms"] if t.strip()]
    offers = {}
    coverage = []
    for q in queries:
        search = merchant.criteria(q, 999999999, "any")
        try:
            rows, total = client._search({**search, "us_only": True}, "price", 200)
        except browse.BrowseError as exc:
            coverage.append(dict(query=q, error=str(exc)))
            break
        ids = set()
        for raw in rows:
            row = browse._listing(raw)
            if not row or not row.title or not row.price or row.country != "US":
                continue
            m = re.fullmatch(r"v1\|(\d{1,18})\|\d+", str(raw.get("itemId")))
            if not m:
                continue
            item = m[1]
            ids.add(item)
            if terms and not any(t in key(row.title) for t in terms):
                continue
            offers[item] = dict(
                id=item,
                title=row.title[:160],
                item_price=row.price,
                shipping=row.shipping,
                total=None if row.shipping is None else round(row.price + row.shipping, 2),
                url="https://www.ebay.com/itm/" + item,
            )
            image = raw.get("image")
            url = image.get("imageUrl") if isinstance(image, dict) else None
            if isinstance(url, str) and re.fullmatch(r"https://i\.ebayimg\.com/images/[A-Za-z0-9_./~%-]{1,300}", url):
                offers[item]["comparison_image_url"] = url
        coverage.append(
            dict(
                query=q, total_reported=total, rows_seen=len(rows), eligible_ids=len(ids), more_pages=total > len(rows)
            )
        )
    # Own listings are not competition. Never infer that an unavailable seller view is empty.
    try:
        own = {x["item_id"] for x in active(cfg)}
    except Exception:
        own = None
    results = [v for k, v in offers.items() if own is None or k not in own]
    results.sort(key=lambda v: (v["total"] is None, v["total"] or v["item_price"]))
    return dict(
        coverage=coverage,
        own_excluded=own is not None,
        title_terms=terms,
        unique_candidates=len(results),
        unknown_shipping=sum(v["total"] is None for v in results),
        omitted=max(0, len(results) - 40),
        basis="US fixed price asks, up to 200 per query. Count only screened titles. Not a census or sales. Unknown freight is not free. Seller photos are for comparison only.",
        matches=results[:40],
    )


def own_listings(cfg):
    import httpx

    from . import seller_api

    with httpx.Client(timeout=12, follow_redirects=False, trust_env=False) as client:
        return [seller_api._listing(n) for n in seller_api._pages(client, seller_api._token(client, cfg))]
