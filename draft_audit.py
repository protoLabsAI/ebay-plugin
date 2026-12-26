"""Check existing submissions against the live draft folder and active seller items."""

import csv
import io
import sqlite3
from contextlib import closing

from . import background, comparison, drafts

FOLDER = "https://www.ebay.com/sh/lst/drafts"
TABLE = r"""(async()=>{
    if(location.pathname!=="/sh/lst/drafts")return {error:"wrong_page"};
    const norm=s=>s.replace(/\s+/g," ").trim();
    const get=()=>[...document.querySelectorAll("tr")].filter(r=>r.querySelector("td.shui-dt-column__title"));
    const count=()=>[...document.querySelectorAll("h1,h2")].map(x=>norm(x.innerText).replaceAll(",","").match(/^Results:\s*(\d+)\s*[-–]\s*(\d+)\s+of\s+(\d+)$/i)).find(Boolean);
    for(let i=0;i<12&&!count();i++)await new Promise(r=>setTimeout(r,100));
    const c=count(), rows=get();
    if(!c)return {error:"unverified_pagination"};
    const data=rows.map(r=>{
        const cell=k=>norm(r.querySelector("td.shui-dt-column__"+k)?.innerText||"");
        const ids=new Set();
        for(const a of r.querySelectorAll('a[href]')){
            const u=new URL(a.href);
            if(u.origin!==location.origin||u.searchParams.get('mode')!=='AddItem')continue;
            const id=u.pathname==='/sl/list'?u.searchParams.get('draft_id'):u.pathname==='/lstng'?u.searchParams.get('draftId'):null;
            if(/^\d{5,22}$/.test(id))ids.add(id);
        }
        return {sku:cell('listingSKU'),title:cell('title'),quantity:cell('quantity'),id:ids.size===1?[...ids][0]:null,
                photo:!!r.querySelector('img[src^="https://i.ebayimg.com/images/"],img[src^="https://i.ebayimg.com/00/s/"]')};
    });
    return {first:+c[1],last:+c[2],total:+c[3],rows:data,
        complete:+c[1]===1 && +c[2]===+c[3] && data.length===+c[3] &&
        rows.every(r=>r.querySelector('td.shui-dt-column__listingSKU')) && data.every(r=>r.title)};
})()"""


def key(s):
    return " ".join(s.split()).casefold()


def local_rows(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = {}
        for number, content, task in db.execute("SELECT id,content,task FROM seller_drafts"):
            r = list(csv.reader(io.StringIO(content.decode())))[-1]
            if len(r) != 10 or r[0] != "Draft" or r[7] != "FixedPrice":
                continue
            rows[number] = dict(
                draft_id=number,
                sku=r[1],
                title=r[3],
                quantity=r[8],
                staged_price=r[9],
                staged_photos=len(r[5].split("|")) if r[5] else 0,
                task=task,
            )
        return rows


def feed(cfg, row, path):
    if not row["task"]:
        return dict(state="prepared")
    try:
        r = drafts.Drafts(path).run(cfg, row["draft_id"], "status", None)
        if r.get("task_id") == row["task"] and r.get("feed_type") == "FX_DRAFT":
            return dict(state=r["state"], reported_success=r.get("draft_created"), errors=r.get("errors", []))
    except Exception:
        pass
    return dict(state="unknown")


def related(row, other):
    return key(row["title"]) == key(other["title"]) or key(row["sku"]) in {
        key(x) for x in [other["sku"], *other.get("variant_skus", [])]
    }


def reconcile(row, all_rows, page, live, report):
    hits = [x for x in page["rows"] if related(row, x)]
    exact = [x for x in hits if row["sku"] == x["sku"] and row["title"] == x["title"]]
    live_ids = [x["item_id"] for x in live if related(row, x)]
    other = [i for i, x in all_rows.items() if i != row["draft_id"] and related(row, x) and x["task"]]
    out = dict(
        row,
        feed=report,
        active_matches=live_ids,
        other_submitted=other,
        folder_candidates=len(hits),
        exact_matches=len(exact),
        can_submit=False,
    )
    if live_ids:
        return dict(out, state="active_or_title_conflict", next_step="Do not submit or change live listings.")
    if not page.get("complete"):
        return dict(out, state="partial_folder", next_step="Coverage incomplete. Do not infer absence or write.")
    if other:
        return dict(out, state="local_conflict", next_step="Reconcile the other submitted IDs. Do not upload.")
    if not hits:
        if not row["task"]:
            return dict(
                out, state="prepared", can_submit=True, next_step="Submit once only for a requested account draft."
            )
        if report["state"] in ("CREATED", "IN_PROCESS", "QUEUED", "SUBMITTED"):
            return dict(out, state="pending", next_step="Recheck this ID with the draft audit. Never repeat submit.")
        return dict(
            out,
            state="not_found",
            feed_disagrees=bool(report.get("reported_success")),
            next_step="No SKU or title match in the full folder or active list. Recheck after processing. No automatic resubmission.",
        )
    if len(hits) != 1 or len(exact) != 1 or not exact[0].get("id") or not row["task"]:
        return dict(
            out,
            state="identity_conflict",
            next_step="A draft shares this title or SKU. Do not create another or edit ambiguous rows.",
        )
    hit = exact[0]
    return dict(
        out,
        state="draft_seen",
        seller_hub_id=hit["id"],
        photo_seen=hit["photo"],
        feed_disagrees=report["state"] in ("FAILED", "COMPLETED_WITH_ERROR", "ABORTED"),
    )


def audit(cfg, store, ids):
    if not 1 <= len(ids) <= 8 or len(set(ids)) != len(ids):
        raise ValueError("Use one to eight distinct local draft IDs.")
    rows = local_rows(store.path)
    if any(i not in rows or not key(rows[i]["sku"]) or not key(rows[i]["title"]) for i in ids):
        raise ValueError("Check draft IDs and ensure a title and SKU are present.")
    live = comparison.own_listings(cfg)
    page = background._connect(cfg.get("profile"), FOLDER, TABLE, 3)
    if page.get("error") or "rows" not in page:
        raise ValueError("Could not verify the Seller Hub page and pagination. Never assume absence.")
    return dict(
        complete=bool(page.get("complete")),
        active_checked=len(live),
        drafts=[reconcile(rows[i], rows, page, live, feed(cfg, rows[i], store.path)) for i in ids],
    )
