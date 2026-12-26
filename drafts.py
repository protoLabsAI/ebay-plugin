"""Seller Hub draft feed. Only a generated one-row Draft CSV can reach eBay."""

from __future__ import annotations

import csv
import html
import io
import re
import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import draft_policies

_API = "https://api.ebay.com"
_TASKS = "/sell/feed/v1/task"
_FOLDER = "https://www.ebay.com/sh/lst/drafts"
_HEADERS = [
    "Action(SiteID=US|Country=US|Currency=USD|Version=1193|CC=UTF-8)",
    "Custom label (SKU)",
    "Category ID",
    "Title",
    "Condition ID",
    "Item photo URL",
    "Description",
    "Format",
    "Quantity",
    "Start price",
]
_SCHEMA = """CREATE TABLE IF NOT EXISTS seller_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content BLOB UNIQUE NOT NULL,
    task TEXT
)"""


class SellerError(RuntimeError):
    kind = "seller"


def _csv(draft, category_id, condition_id, photos):
    if not re.fullmatch("[1-9][0-9]{0,9}", category_id):
        raise ValueError("Provide a verified numeric US eBay category_id.")
    if condition_id and not re.fullmatch("[1-9][0-9]{3}", condition_id):
        raise ValueError("Use the category's numeric eBay condition_id or leave it blank.")
    if len(photos) > 12 or len("|".join(photos)) > 2048:
        raise ValueError("Supply at most 12 photo URLs, 2048 characters combined.")
    for photo in photos:
        url = urlsplit(photo)
        if url.scheme != "https" or not url.hostname or url.username or re.search(r"[|\s]", photo):
            raise ValueError("Use public HTTPS product photo URLs only, or add photos later in Seller Hub.")
    if any(ord(c) < 32 for c in draft["sku"]):
        raise ValueError("Use a single-line SKU without control characters.")
    if any(text.startswith(("=", "+", "-", "@")) for text in (draft["sku"], draft["title"])):
        raise ValueError("Avoid spreadsheet formula prefixes in the title and SKU.")
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["#INFO Version=1.0.0 Template=eBay-draft-listings-template_US", *([""] * (len(_HEADERS) - 1))])
    writer.writerow(_HEADERS)
    description = "<br>".join(html.escape(line) for line in draft["description"].splitlines())
    writer.writerow(
        [
            "Draft",
            draft["sku"],
            category_id,
            draft["title"],
            condition_id,
            "|".join(photos),
            description,
            "FixedPrice",
            draft["quantity"],
            f"{draft['price']:.2f}",
        ]
    )
    return output.getvalue().encode("utf-8")


def _response(response, expected):
    if response.status_code in (401, 403):
        raise SellerError("Check the production seller token and sell.inventory permission in eBay Settings.")
    if response.status_code not in expected:
        raise SellerError(f"Seller feed request failed (HTTP {response.status_code}).")
    return response


def _auth(client, cfg):
    token = str(cfg.get("seller_token") or "").strip()
    if not token:
        raise SellerError("Configure a production seller OAuth token in eBay Settings or use export for Seller Hub.")
    if cfg.get("seller_refresh") is True:
        if not cfg.get("client_id") or not cfg.get("client_secret"):
            raise SellerError("A seller refresh token also requires App ID and Cert ID in Settings.")
        response = _response(
            client.post(
                "/identity/v1/oauth2/token",
                auth=(cfg["client_id"], cfg["client_secret"]),
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": token,
                    "scope": "https://api.ebay.com/oauth/api_scope/sell.inventory",
                },
            ),
            {200},
        )
        token = response.json().get("access_token")
        if not token:
            raise SellerError("eBay did not return a seller access token.")
    return {"Authorization": "Bearer " + token, "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"}


def _row_errors(client, headers, task):
    """Keep only error fields from our single-row result. Never echo the full upload."""
    limit = 512 * 1024
    try:
        with client.stream("GET", f"{_TASKS}/{task}/download_result_file", headers=headers) as response:
            if response.status_code != 200:
                return []
            data = bytearray()
            for chunk in response.iter_bytes(16384):
                data.extend(chunk)
                if len(data) > limit:
                    return []
        if data.startswith(b"PK"):
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                files = [e for e in archive.infolist() if not e.is_dir()]
                if len(files) != 1 or files[0].file_size > limit:
                    return []
                with archive.open(files[0]) as f:
                    data = f.read(limit + 1)
        text = data.decode("utf-8-sig", errors="replace")
        lines = (line for line in text.splitlines() if line.strip() and not line.startswith("#"))
        errors = []
        for row in csv.DictReader(lines):
            fields = {k.replace(" ", "").lower(): v.strip() for k, v in row.items() if k and v}
            code = fields.get("errorcode", "")
            message = fields.get("errormessage", "")
            if code or message:
                errors.append(dict(code=code[:80], message=message[:360]))
            if len(errors) >= 3:
                break
        if not errors:
            # File-level failures sometimes omit the CSV header.
            match = re.search(r"\bBAF\.Error\.\d+\b", text)
            if match:
                errors.append(dict(code=match[0], message="File-level rejection. See Seller Hub Reports."))
        return errors
    except (httpx.HTTPError, OSError, ValueError, RuntimeError, zipfile.BadZipFile, csv.Error):
        return []


class Drafts:
    def __init__(self, path):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(_SCHEMA)

    def stage(self, draft, category_id, condition_id, photos):
        content = _csv(draft, category_id, condition_id, photos)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR IGNORE INTO seller_drafts(content) VALUES (?)", (content,))
            return db.execute("SELECT id FROM seller_drafts WHERE content=?", (content,)).fetchone()[0]

    def run(self, cfg, draft_id, action, save_media, packed_oz=0, package_inches=None):
        packed = draft_policies.package(packed_oz, package_inches)
        if packed and action not in ("apply_policies", "verify_policies"):
            raise ValueError("Use package measurements with apply_policies or verify_policies after the upload.")
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT content,task FROM seller_drafts WHERE id=?", (draft_id,)).fetchone()
        if not row:
            raise ValueError("Unknown draft_id. Prepare the listing with a category_id first.")
        content, task = row
        result = {"ok": True, "draft_id": draft_id, "published": False, "seller_hub": _FOLDER}
        if action == "locate":
            if not task:
                raise ValueError("Only submitted drafts can be located.")
            from .background import locate_draft

            record = list(csv.reader(io.StringIO(content.decode("utf-8"))))[-1]
            return dict(result, folder_check=locate_draft(cfg.get("profile"), record[1], record[3]))
        if action == "export":
            if not save_media:
                raise SellerError("CSV export requires a host with media storage.")
            ref = save_media(content, "text/csv")
            return {
                **result,
                "csv": ref.url,
                "task_id": task,
                "state": "exported",
                "next_step": "Upload once via Seller Hub Reports → Uploads. Check existing tasks before uploading.",
            }
        policy_action = action in ("apply_policies", "verify_policies")
        if policy_action and not task:
            raise ValueError("Only submitted drafts can use business policies.")
        if not policy_action and action not in ("submit", "status"):
            raise ValueError("Choose submit, status, locate, apply_policies, verify_policies or export.")
        if not task and action == "status":
            return {**result, "state": "prepared"}
        try:
            with httpx.Client(base_url=_API, timeout=20, follow_redirects=False) as client:
                headers = _auth(client, cfg)
                if not task:
                    response = _response(
                        client.post(_TASKS, headers=headers, json={"feedType": "FX_DRAFT", "schemaVersion": "1.0"}),
                        {202},
                    )
                    path = urlsplit(response.headers.get("Location", "")).path
                    match = re.fullmatch(r"/sell/feed/v1/task/([a-zA-Z0-9_-]+)", path)
                    if not match:
                        raise SellerError("eBay did not supply a usable feed task ID. No file was uploaded.")
                    task = match[1]
                    # Claim the upload before sending bytes. A crash, timeout or competing invocation
                    # must never cause a second upload. An empty eBay task creates no draft.
                    with closing(sqlite3.connect(self.path)) as db, db:
                        claimed = db.execute(
                            "UPDATE seller_drafts SET task=? WHERE id=? AND task IS NULL", (task, draft_id)
                        ).rowcount
                    if not claimed:
                        raise SellerError("This draft already has a submission. Check its status.")
                    _response(
                        client.post(
                            f"{_TASKS}/{task}/upload_file",
                            headers=headers,
                            files={"file": ("draft.csv", content, "text/csv")},
                        ),
                        {200, 202},
                    )
                    return {
                        **result,
                        "state": "submitted",
                        "task_id": task,
                        "next_step": "Processing. Use status to verify creation before reporting success.",
                    }
                response = _response(client.get(f"{_TASKS}/{task}", headers=headers), {200})
                data = response.json()
                if data.get("taskId") != task or data.get("feedType") not in {"FX_DRAFT", "FX_LISTING"}:
                    raise SellerError("Unexpected eBay task response.")
                status = data.get("status")
                summary = data.get("uploadSummary") or {}
                created = status == "COMPLETED" and summary.get("successCount") == 1 and not summary.get("failureCount")
                failed = status in {"COMPLETED_WITH_ERROR", "FAILED", "ABORTED"} or bool(summary.get("failureCount"))
                eligible = created and data["feedType"] == "FX_DRAFT"
                if policy_action and not eligible:
                    return dict(result, ok=False, task_id=task, error="Policies require a confirmed FX_DRAFT upload.")
                if policy_action:
                    record = list(csv.reader(io.StringIO(content.decode("utf-8"))))[-1]
                    check = draft_policies.reconcile(
                        cfg,
                        record[1],
                        record[3],
                        action == "apply_policies",
                        packed,
                        price=record[9],
                        quantity=record[8],
                    )
                    return dict(
                        result,
                        task_id=task,
                        draft_created=True,
                        ok=bool(check.get("policies_verified")) and not check.get("error"),
                        **check,
                    )
                next_step = "Creation unconfirmed. Check Seller Hub Reports → Uploads before taking further action."
                if created:
                    next_step = "Check shipping, returns and item specifics in Seller Hub."
                    if eligible and draft_policies.configured(cfg):
                        next_step = "Call apply_policies on this draft_id with known packed_oz and package_inches if supplied. Fill blank policies and check shipping."
                return {
                    **result,
                    "ok": not failed,
                    "success_count": summary.get("successCount"),
                    "failure_count": summary.get("failureCount"),
                    "feed_type": data["feedType"],
                    "errors": _row_errors(client, headers, task) if failed else [],
                    "task_id": task,
                    "state": status,
                    "draft_created": created,
                    "next_step": next_step,
                }
        except (httpx.HTTPError, ValueError, AttributeError, SellerError) as exc:
            message = str(exc) if isinstance(exc, SellerError) else "Could not confirm the eBay feed response."
            return {
                **result,
                "ok": False,
                "error_kind": "seller",
                "error": message,
                "task_id": task,
                "next_step": "Check status and Seller Hub Reports before retrying."
                if task
                else "Review seller setup or export the CSV.",
            }
