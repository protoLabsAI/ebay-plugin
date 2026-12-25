"""Drain the optional eBay account-deletion relay without exposing the agent.

The Worker durably acknowledges untrusted requests. Only eBay-verified requests
reach the operator's private review directory. No model or tool sees the payload.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from .browse import Browse

_HASHES = {"SHA1": hashes.SHA1, "SHA256": hashes.SHA256}
_API = "https://api.ebay.com"
_KEYS = "/commerce/notification/v1/public_key/"


def _decode(value):
    return base64.b64decode(value + "=" * (-len(value) % 4), validate=True)


class ReviewBusy(Exception):
    """Another receiver or the local screening job owns the queue."""


class Relay:
    def __init__(self, root: Path, cfg):
        self.root = root
        # Require a real boolean, matching the operator command. Reload after settings changes.
        self.cfg = cfg
        if root.is_symlink():
            raise ValueError("Unsafe relay directory")
        connection = json.loads((root / "relay.json").read_text())
        url = urlsplit(connection["endpoint"])
        if url.scheme != "https" or not re.fullmatch(r"[a-z0-9-]+\.[a-z0-9-]+\.workers\.dev", url.netloc):
            raise ValueError("Expected a workers.dev callback")
        self.pending = f"https://{url.netloc}/pending"
        self.headers = {"Authorization": "Bearer " + connection["secret"]}
        self.app = Browse(cfg)
        self.keys = {}

    def _public_key(self, client, kid):
        now = time.monotonic()
        hit = self.keys.get(kid)
        if hit and hit[0] > now:
            return hit[1:]
        token = self.app.access_token(client)
        response = client.get(_KEYS + kid, headers={"Authorization": "Bearer " + token})
        if response.status_code == 404:
            return None
        data = response.raise_for_status().json()
        digest = data["digest"].upper().replace("-", "")
        if data["algorithm"].upper() != "ECDSA" or digest not in _HASHES:
            raise ValueError("Unsupported eBay public key")
        body = data["key"].replace("-----BEGIN PUBLIC KEY-----", "").replace("-----END PUBLIC KEY-----", "")
        key = serialization.load_der_public_key(_decode("".join(body.split())))
        if not isinstance(key, ec.EllipticCurvePublicKey):
            raise ValueError("Unexpected eBay key type")
        if len(self.keys) >= 64:
            self.keys.clear()
        self.keys[kid] = (now + 3600, key, digest)
        return key, digest

    def _verify(self, client, row):
        try:
            header = json.loads(_decode(row["signature"]))
            kid = header["kid"]
            if not re.fullmatch("[a-zA-Z0-9_-]{1,128}", kid) or header["alg"].lower() != "ecdsa":
                return None
            signature = _decode(header["signature"])
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
        # Auth and transient key-service failures propagate. Never discard a batch on outage.
        material = self._public_key(client, kid)
        if not material:
            return None
        key, digest = material
        try:
            key.verify(signature, row["raw"].encode("utf-8"), ec.ECDSA(_HASHES[digest]()))
        except InvalidSignature:
            return None
        event = json.loads(row["raw"])
        if event["metadata"]["topic"] != "MARKETPLACE_ACCOUNT_DELETION":
            return None
        return event["notification"]

    def _save(self, notice):
        folder = self.root / "review"
        folder.mkdir(mode=0o700, exist_ok=True)
        digest = hashlib.sha256(notice["notificationId"].encode()).hexdigest()
        path = folder / (digest + ".json")
        flagged = self.root / "flagged"
        if folder.is_symlink() or flagged.is_symlink() or path.is_symlink() or (flagged / path.name).is_symlink():
            raise ValueError("Unsafe review directory")
        if path.is_file() or (flagged / path.name).is_file():
            return
        fields = {k: notice["data"][k] for k in ("userId", "username", "eiasToken") if notice["data"].get(k)}
        with tempfile.NamedTemporaryFile(dir=folder, mode="w", delete=False) as tmp:
            json.dump({"eventDate": notice.get("eventDate"), "identifiers": fields}, tmp, indent=2)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)

    def _notices(self, name):
        folder = self.root / name
        if folder.is_symlink():
            raise ValueError("Unsafe review directory")
        try:
            return [p for p in folder.iterdir() if p.name.endswith(".json")]
        except FileNotFoundError:
            return []

    def status(self):
        # Serialize acknowledgements and local disposition with the operator job.
        lock_path = self.root / "receiver.lock"
        if lock_path.is_symlink():
            raise ValueError("Unsafe lock")
        with contextlib.closing(sqlite3.connect(lock_path, timeout=0.25)) as lock:
            try:
                lock.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                if getattr(error, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_BUSY:
                    raise ReviewBusy() from error
                raise
            count = self.drain()
            flagged = 0
            for notice in self._notices("flagged"):
                ack = notice.with_suffix(".ack")
                if ack.is_symlink() or not ack.is_file():
                    flagged += 1
            if self.cfg.get("deletion_auto_review") is True and count:
                # Let the separate scheduled checker run before reporting a backlog.
                count = sum(time.time() - p.lstat().st_mtime >= 900 for p in self._notices("review"))
            if flagged:
                return (
                    f"eBay deletions: {flagged} unacknowledged possible match(es), {count} pending review. "
                    f"Compare identifiers in {self.root / 'flagged'} with your saved records privately. "
                    "To mute one reminder, create an empty .ack file beside the .json with the same base name. "
                    "Review is still required."
                )
            if count:
                return f"{count} verified eBay deletion notice(s) need review in {self.root / 'review'}."
            return None

    def drain(self):
        with httpx.Client(base_url=_API, timeout=10, follow_redirects=False) as client:
            for _ in range(10):
                rows = client.get(self.pending, headers=self.headers).raise_for_status().json()
                if not rows:
                    break
                for row in rows:
                    notice = self._verify(client, row)
                    if notice:
                        self._save(notice)
                client.delete(
                    self.pending, params={"id": [r["id"] for r in rows]}, headers=self.headers
                ).raise_for_status()
                if len(rows) < 100:
                    break
        return len(self._notices("review"))


def register_relay(registry, cfg):
    from graph import sdk

    root = sdk.plugin_store(plugin_id=registry.plugin_id) / "account-deletion"
    if not (root / "relay.json").exists():
        return
    if not (cfg.get("client_id") and cfg.get("client_secret")):
        registry.report_setup_gap(
            "deletion", "Enter production App ID and Cert ID to verify queued eBay deletion notices."
        )
        return
    relay = Relay(root, cfg)
    stop = asyncio.Event()

    async def poll():
        while not stop.is_set():
            try:
                message = await asyncio.to_thread(relay.status)
            except ReviewBusy:
                # Preserve the last status until we can inspect the queue again.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=15)
                continue
            except sqlite3.Error:
                message = "Could not access the local eBay deletion queue. Check storage and permissions. Will retry."
            except Exception:
                message = "Could not verify the eBay deletion inbox. Check connectivity and production app credentials. Will retry."
            if not stop.is_set():
                registry.report_setup_gap("deletion", message)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=300)

    registry.register_surface(lambda: asyncio.create_task(poll()), stop=stop.set, name="ebay-account-deletion")
