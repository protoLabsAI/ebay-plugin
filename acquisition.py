"""Local acquisition worksheet. Only an explicit research request opens Seller Hub."""

import json
import math
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median
from urllib.parse import urlencode

from .fees import net_proceeds, schedule_from_config
from .history import normalize_key


def catalog():
    return json.loads(Path(__file__).with_name("battleforces.json").read_text(encoding="utf-8"))


# Only read the visible, aggregate item rows. No orders, buyers, cookies or account metadata.
SCRIPT = r"""(()=>{
const p=new URLSearchParams(location.search);
const rows=[...document.querySelectorAll("table")].filter(e=>e.getBoundingClientRect().height)
.flatMap(e=>[...e.querySelectorAll("tr")]).filter(t=>t.querySelector("td")).slice(0,50)
.map(t=>{const a=t.querySelector("a[href*='/itm/']");
return [a?.pathname,a?.innerText,...[...t.querySelectorAll("td")].slice(2).map(n=>n.innerText.slice(0,80))]});
return {path:location.origin==="https://www.ebay.com"?location.pathname:"",
 market:p.get("marketplace"),q:p.get("keywords"),tab:p.get("tabName"),duration:p.get("dayRange"),
 gate:location.host.includes("signin")||/security measure|captcha|pardon our interruption/i.test(document.title),
 rows:document.querySelector(".aggregate-metric")?rows:[]}
})()"""


def research_url(query, days=30):
    return "https://www.ebay.com/sh/research?" + urlencode(
        dict(marketplace="EBAY-US", keywords=query, dayRange=days, categoryId=0, tabName="SOLD")
    )


def parse(query, page, observed, days=30):
    if page.get("gate") or page.get("path") != "/sh/research":
        raise ValueError("Open Seller Hub Product Research and check sign-in and browser verification.")
    if (page.get("market"), page.get("q"), page.get("tab"), page.get("duration")) != (
        "EBAY-US",
        query,
        "SOLD",
        str(days),
    ):
        raise ValueError("Wrong marketplace, query or sales period. Retry Product Research.")
    rows = {}
    for row in page.get("rows", [])[:50]:
        if not isinstance(row, list) or len(row) != 8:
            continue
        path, title, _, _, qty, sales, _, last = row
        match = re.fullmatch(r"/itm/([0-9]{9,18})", path or "")
        if (
            not match
            or not title
            or not re.fullmatch(r"\$[\d,]+\.\d\d", sales or "")
            or not re.fullmatch(r"[\d,]+", qty or "")
        ):
            continue
        key = match[1]
        units = int(qty.replace(",", ""))
        gross = float(sales[1:].replace(",", ""))
        if units > 0 and 0 < gross < 1e10:
            rows[key] = dict(
                id=key,
                title=title[:180],
                sold=units,
                item=round(gross / units, 2),
                gross=gross,
                last=last,
                preorder=bool(re.search(r"pre[ -]?(?:order|sale|release)", title, re.I)),
            )
    if not rows:
        raise ValueError("No usable sold rows returned. Check the query or sign-in. No prices updated.")
    return dict(query=query, observed=observed, rows=list(rows.values()), url=research_url(query, days))


def connect(path):
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS acquisition(kind TEXT, name TEXT, payload TEXT, PRIMARY KEY(kind,name))")
    return db


def save(db, kind, name, payload):
    db.execute("INSERT OR REPLACE INTO acquisition VALUES(?,?,?)", (kind, normalize_key(name), json.dumps(payload)))
    db.commit()


def load(db, kind):
    return {
        key: json.loads(value)
        for key, value in db.execute("SELECT name,payload FROM acquisition WHERE kind=?", (kind,))
    }


def screen(db, query, observed, ids):
    db.execute("BEGIN IMMEDIATE")
    stored = db.execute(
        "SELECT payload FROM acquisition WHERE kind='research' AND name=?", (normalize_key(query),)
    ).fetchone()
    if not stored or json.loads(stored[0])["observed"] != observed:
        raise ValueError("Research this exact query first and use its current observed timestamp.")
    data = json.loads(stored[0])
    selected = [r for r in data["rows"] if r["id"] in ids]
    if len(selected) != len(ids):
        raise ValueError("Choose distinct listing IDs from this research result.")
    summary = summarize(query, observed, selected)
    save(db, "review", query, summary)
    return public_summary(summary)


def public_summary(summary):
    return {k: v for k, v in summary.items() if k != "titles"}


def summarize(query, observed, selected):
    live = [r for r in selected if not r["preorder"]]
    units = sum(r["sold"] for r in live)
    summary = dict(
        query=query,
        observed=observed,
        titles={r["id"]: r["title"] for r in live},
        ids=[r["id"] for r in live],
        listings=len(live),
        sold=units,
        preorders=sum(r["sold"] for r in selected if r["preorder"]),
        price=round(min(median(r["item"] for r in live), sum(r["gross"] for r in live) / units), 2) if live else None,
        largest=max((r["sold"] for r in live), default=0),
    )
    return summary


def week(db, data, monthly=None):
    db.execute("BEGIN IMMEDIATE")
    query = data["query"]
    r = load(db, "review").get(normalize_key(query))
    if not r:
        raise ValueError("Screen a monthly sample first.")
    if monthly:
        checked = [x for x in monthly["rows"] if r["titles"].get(x["id"]) == x["title"]]
        r = summarize(query, monthly["observed"], checked)
    matched = [x for x in data["rows"] if r["titles"].get(x["id"]) == x["title"] and not x["preorder"]]
    qty = sum(x["sold"] for x in matched)
    r.update(
        weekly=qty,
        weekly_observed=data["observed"],
        weekly_price=round(sum(x["gross"] for x in matched) / qty, 2) if qty else None,
    )
    if monthly:
        db.execute(
            "INSERT OR REPLACE INTO acquisition VALUES(?,?,?)", ("research", normalize_key(query), json.dumps(monthly))
        )
    save(db, "review", query, r)
    return public_summary(r)


def validate(landed, budget, options):
    for x in [landed, budget]:
        if x is not None and not 0.01 <= x <= 10_000_000:
            raise ValueError("Supply positive landed cost and budget in USD or omit them.")
    if not all(0 <= v <= (1000 if k == "hourly" else 99) for k, v in options.items()):
        raise ValueError("Use percentages 0–99 and hourly labor 0–1000.")


def parts(items):
    if not items or len(items) > 100:
        raise ValueError("Supply 1–100 distinct sale units.")
    seen = set()
    result = []
    for item in items:
        p = {"quantity": 1, "postage": 6, "pack": 1, "minutes": 10, **item}
        if set(p) - {"price_cap"} != {"name", "query", "quantity", "postage", "pack", "minutes"} or any(
            not isinstance(p[k], str) or not p[k].strip() or len(p[k]) > 180 for k in ("name", "query")
        ):
            raise ValueError("Each row needs a name and exact sold query. Optional quantity, postage, pack, minutes.")
        if (
            ("price_cap" in p and (type(p["price_cap"]) not in (int, float) or not 0.01 <= p["price_cap"] <= 1_000_000))
            or type(p["quantity"]) is not int
            or not 1 <= p["quantity"] <= 10000
            or not all(type(p[k]) in (float, int) and 0 <= p[k] <= 10000 for k in ("postage", "pack", "minutes"))
        ):
            raise ValueError("Check positive integer quantities and non-negative handling costs.")
        key = normalize_key(p["query"])
        if key in seen:
            raise ValueError("Combine repeated sale queries using quantity.")
        seen.add(key)
        result.append(p)
    return result


def add_box(db, name, sealed, source, items):
    from urllib.parse import urlsplit

    uri = urlsplit(source)
    if uri.scheme != "https" or not uri.hostname or uri.username or uri.password or len(source) > 1000:
        raise ValueError("Provide a public HTTPS contents source.")
    if (
        not sealed.strip()
        or max(len(name), len(sealed)) > 180
        or normalize_key(name) in {normalize_key(b["name"]) for b in catalog()}
    ):
        raise ValueError("Use a distinct box name and sealed query, up to 180 characters.")
    lines = parts(items)
    if normalize_key(sealed) in {normalize_key(p["query"]) for p in lines}:
        raise ValueError("The sealed query must differ from all component searches.")
    save(db, "box", name, dict(name=name, source=source, sealed=sealed, items=lines, notes="Workspace catalog"))
    return {"saved": name}


def collection(db, cfg, items, landed, budget, opts):
    schedule = schedule_from_config(cfg.get("fees"))
    lot = value(parts(items), load(db, "review"), schedule, landed, **opts)
    if lot["limit"] is not None:
        lot["limit"] = min(lot["limit"], budget) if budget is not None else lot["limit"]
    lot["opening"] = round(lot["limit"] * 0.8, 2) if lot["limit"] else None
    return {"lot": lot, "fees": schedule.as_dict(), "assumptions": opts}


def value(lines, reviews, schedule, landed, *, stress_pct=10, margin_pct=15, tax_pct=7, reserve_pct=3, hourly=20):
    totals = dict(gross=0, stress=0, fees=0, shipping=0, labor=0, reserve=0, orders=0)
    capacity = []
    credited = []
    indicative = 0
    priced = 0
    now = datetime.now(UTC)
    used = set()
    for part in lines:
        name = normalize_key(part["query"])
        r = reviews.get(name, {})
        qty = part["quantity"]
        reason = None
        if not r:
            reason = "unscreened"
        elif used.intersection(r["ids"]):
            reason = "overlapping evidence"
        elif now - datetime.fromisoformat(r["observed"]) > timedelta(days=7):
            reason = "stale"
        elif r["sold"] < 5 or r["listings"] < 3 or not r["price"]:
            reason = "thin"
        elif r["largest"] * 5 > r["sold"] * 4:
            reason = "concentrated"
        if r.get("price") and reason not in ("stale", "overlapping evidence"):
            used.update(r["ids"])
            priced += 1
            indicative += r["price"] * qty
        row = {
            **part,
            **{k: v for k, v in r.items() if k not in ("ids", "query", "titles")},
            "excluded": reason,
            "net": 0,
        }
        credited.append(row)
        if reason:
            continue
        recent = r.get("weekly_observed") and now - datetime.fromisoformat(r["weekly_observed"]) <= timedelta(days=2)
        price = min(r["price"], r.get("weekly_price") or r["price"]) if recent else r["price"]
        price = min(price, part.get("price_cap", price))
        row["basis"] = price
        stress = round(price * (1 - stress_pct / 100), 2)
        fees = net_proceeds(sale_price=stress, sales_tax=stress * tax_pct / 100, schedule=schedule, promoted=True)[
            "fees"
        ]["total"]
        shipping = part["postage"] + part["pack"]
        labor = round(part["minutes"] * hourly / 60, 2)
        reserve = round(stress * reserve_pct / 100, 2)
        row["net"] = round((stress - fees - shipping - labor - reserve) * qty, 2)
        if row["net"] <= 0:
            row.update(excluded="costs exceed proceeds", net=0)
            continue
        for k, v in dict(
            gross=price, stress=stress, fees=fees, shipping=shipping, labor=labor, reserve=reserve, orders=1
        ).items():
            totals[k] += v * qty
        capacity.append(
            min(r["sold"] // (qty * 10), r["weekly"] // qty)
            if recent and r["weekly"] >= 5 and r["listings"] >= 5 and r["largest"] * 2 <= r["sold"]
            else 0
        )
    net = round(sum(line["net"] for line in credited), 2)
    totals = {k: round(v, 2) for k, v in totals.items()}
    limit = max(0, round(net - round(totals["stress"] * margin_pct / 100, 2), 2)) if capacity else None
    return dict(
        **totals,
        priced=priced,
        indicative=round(indicative, 2),
        net=net,
        limit=limit,
        profit=round(net - landed, 2) if landed is not None and capacity else None,
        lines=credited,
        covered=len(capacity),
        capacity=min(capacity, default=0) if len(capacity) == len(credited) else 0,
    )


def evaluate(box, reviews, schedule, landed, budget, opts):
    lines = parts(box["items"])
    result = dict(name=box["name"], source=box["source"], notes=box["notes"])
    result["split"] = value(lines, reviews, schedule, landed, **opts)
    sealed = dict(name="Sealed box", query=box["sealed"], quantity=1, postage=15, pack=2, minutes=12)
    result["sealed"] = value([sealed], reviews, schedule, landed, **opts)
    best = max(("sealed", "split"), key=lambda k: result[k]["limit"] or 0)
    route = result[best]
    limit = route["limit"]
    units = 0
    if landed and budget and limit and limit >= landed:
        units = min(math.floor(round(budget * 100) / round(landed * 100)), route["capacity"])
    return dict(**result, best=best if limit else None, limit=limit, units=units)


def lookup(db, cfg, query="", landed=None, budget=None, **opts):
    opts = {"stress_pct": 10, "margin_pct": 15, "tax_pct": 7, "reserve_pct": 3, "hourly": 20, **opts}
    boxes = []
    schedule = schedule_from_config(cfg.get("fees"))
    reviews = load(db, "review")
    for box in catalog() + list(load(db, "box").values()):
        terms = normalize_key(query).split()
        text = " ".join(
            [box["name"], box["sealed"], box["notes"], *(p["name"] + " " + p["query"] for p in box["items"])]
        )
        if all(t in {"40k", "warhammer", "battleforce", "box", "fomo"} or t in normalize_key(text) for t in terms):
            boxes.append(evaluate(box, reviews, schedule, landed, budget, opts))
    boxes.sort(key=lambda b: b["limit"] or 0, reverse=True)
    return {"ok": True, "boxes": boxes, "fees": schedule.as_dict(), "assumptions": opts}
