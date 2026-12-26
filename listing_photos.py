"""Explicit handoff from an Inventory item to eBay Picture Services."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

import httpx

from .drafts import _API, SellerError, _auth

_ENDPOINT = "https://apim.ebay.com/commerce/media/v1_beta/image/create_image_from_file"
_TYPES = {"image/jpeg": "jpg", "image/png": "png"}


def inventory_photos(item_id, ids):
    if (
        not item_id.strip()
        or not 1 <= len(ids) <= 12
        or len(set(ids)) != len(ids)
        or any(not re.fullmatch("[a-f0-9]{32}", i) for i in ids)
    ):
        raise ValueError("Select one to twelve distinct Inventory photo IDs for one item.")
    try:
        from graph import sdk

        get_photo = sdk.service("inventory.item_photo")
    except (ImportError, AttributeError):
        get_photo = None
    if not get_photo:
        raise ValueError("Enable Inventory 0.20.1 or later on this agent.")
    selected = []
    size = 0
    for pid in ids:
        result = get_photo(item_id, pid)
        if not result:
            raise ValueError("A selection is missing, changed, stock, or belongs to another item. Check inventory_get.")
        data, mime = result
        if mime not in _TYPES or not data or len(data) > 12 * 1024 * 1024:
            raise ValueError("Use a JPEG or PNG of at most 12 MiB.")
        size += len(data)
        if size > 48 * 1024 * 1024:
            raise ValueError("Split selections over 48 MiB into smaller batches.")
        selected.append((pid, data, mime))
    return selected


def upload(cfg, item_id, ids):
    return upload_selected(cfg, item_id, inventory_photos(item_id, ids))


def upload_selected(cfg, item_id, photos):
    """Send the exact bytes validated for this request."""
    urls = []
    image_ids = {}
    result = dict(ok=False, item_id=item_id, photo_urls=urls, image_ids=image_ids, attached=False, published=False)
    current = None
    try:
        with httpx.Client(base_url=_API, timeout=35, follow_redirects=False) as client:
            headers = _auth(client, cfg)
            for pid, data, mime in photos:
                current = pid
                response = client.post(
                    _ENDPOINT, headers=headers, files={"image": ("photo." + _TYPES[mime], data, mime)}
                )
                if response.status_code not in (200, 201):
                    raise SellerError(
                        f"Picture Services returned HTTP {response.status_code}. Check seller access and image format."
                    )
                location = response.headers.get("location", "")
                resource = re.fullmatch(
                    r"https://apim\.ebay\.com/commerce/media/v1_beta/image/([a-zA-Z0-9_~.-]{1,256})", location
                )
                if resource:
                    image_ids[pid] = resource.group(1)
                url = response.json().get("imageUrl")
                if (
                    not isinstance(url, str)
                    or not re.fullmatch(r"https://[a-zA-Z0-9.-]+\.ebayimg\.com/[^|\s]+", url)
                    or urlsplit(url).fragment
                    or not re.fullmatch(r"(?:set_id=[0-9a-fA-F]{1,32})?", urlsplit(url).query)
                ):
                    raise SellerError("eBay accepted the image but returned an unsupported URL. Do not upload again.")
                urls.append(url)
    except (httpx.HTTPError, ValueError, AttributeError, SellerError) as exc:
        return dict(
            result,
            failed_photo_id=current,
            error=str(exc) if isinstance(exc, SellerError) else "Unable to confirm the image upload.",
        )
    return dict(
        result,
        ok=True,
        next_step="Photos are hosted only. Supply photo_urls to ebay_prepare_listing for a new draft. Never recreate an existing draft.",
    )
