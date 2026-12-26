"""Append approved Inventory photos to the same submitted, unpublished draft."""

import base64
import csv
import io
import re
import sqlite3
import threading
from contextlib import closing

from . import background, draft_policies, listing_photos

_lock = threading.Lock()


def photos(cfg, store, draft_id, sku, ids, expected):
    with closing(sqlite3.connect(store.path)) as db:
        row = db.execute("SELECT content,task FROM seller_drafts WHERE id=?", (draft_id,)).fetchone()
    if not row or not row[1]:
        raise ValueError("Use an existing submitted draft ID.")
    record = list(csv.reader(io.StringIO(row[0].decode())))[-1]
    if not sku or sku != record[1] or record[7] != "FixedPrice":
        raise ValueError("Check the submitted fixed-price draft and exact Inventory SKU.")
    if ids and (expected < 0 or expected + len(ids) > 24):
        raise ValueError("Inspect the draft first. Supply the current count and stay within 24 photos.")
    images = listing_photos.inventory_photos(sku, ids) if ids else []
    profile = cfg.get("profile")
    result = dict(ok=False, draft_id=draft_id, sku=sku, published=False, verified_photo_ids=[])
    with _lock:
        match = background.locate_draft(profile, sku, record[3])
        ref = match.get("draftId")
        if match.get("matches") != 1 or not ref:
            raise ValueError("Cannot identify one submitted draft. Never recreate it to add photos.")
        args = profile, ref, sku, record[3], cfg.get("draft_shipping_policy", ""), cfg.get("draft_return_policy", "")

        def read():
            return draft_policies.check(*args, False, quantity=record[8])

        info = read()
        result["photo_count"] = info.get("photo_count")
        old = info.get("gallery")
        price = info.get("price_in_editor") or ""
        if (
            not isinstance(old, list)
            or len(old) != result["photo_count"]
            or not info.get("fixed_price")
            or not info.get("quantity_match")
            or not re.fullmatch(r"[0-9]+\.[0-9]{2}", price)
            or float(price) <= 0
        ):
            return dict(result, error="Check gallery, quantity and saved fixed price. No upload.")
        if ids and (len(old) != expected or (not old and (record[5] or match.get("hasPhoto")))):
            return dict(result, error="Draft photo count changed or disagrees with the folder. Inspect before editing.")
        for pid, data, mime in images:
            # Claim each selected ID before touching the uploader, including across restarts.
            with closing(sqlite3.connect(store.path)) as db, db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS draft_photo_attempts (ref TEXT, photo TEXT, PRIMARY KEY(ref,photo))"
                )
                if not db.execute("INSERT OR IGNORE INTO draft_photo_attempts VALUES (?,?)", (ref, pid)).rowcount:
                    return dict(
                        result, error="This photo was already attempted. Inspect the draft before further changes."
                    )
            image = [listing_photos._TYPES[mime], base64.b64encode(data).decode("ascii")]
            result["photo_count"] = None
            try:
                attempt = draft_policies.check(
                    *args, True, mode="photo", price=price, quantity=record[8], keep=True, image=image, old_photos=old
                )
                if attempt.get("error") and attempt.get("upload_started") is False and not attempt.get("attempted"):
                    # Only a positive pre-dispatch refusal releases a claim. Timeouts remain claimed.
                    with closing(sqlite3.connect(store.path)) as db, db:
                        db.execute("DELETE FROM draft_photo_attempts WHERE ref=? AND photo=?", (ref, pid))
                    return dict(result, error=attempt["error"], upload_started=False)
                info = read()
            except Exception:
                return dict(result, error="Upload uncertain. Inspect the same draft. Do not retry.")
            new = info.get("gallery")
            result["photo_count"] = info.get("photo_count")
            if (
                not attempt.get("attempted")
                or not isinstance(new, list)
                or len(new) != len(old) + 1
                or new[:-1] != old
                or info.get("price_in_editor") != price
                or not info.get("quantity_match")
                or not info.get("fixed_price")
                or len(new) != result["photo_count"]
            ):
                return dict(
                    result, error="Could not verify the saved gallery and original order. Do not repeat the upload."
                )
            result["verified_photo_ids"].append(pid)
            old = new
        return dict(result, ok=True)
