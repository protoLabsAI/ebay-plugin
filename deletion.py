"""Drain the optional eBay account-deletion relay without exposing the agent.

The Worker durably acknowledges untrusted requests. Only eBay-verified requests
reach the operator's private review directory. No model or tool sees the payload.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import inspect
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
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


@dataclass(frozen=True)
class ReviewAlert:
    message: str
    step: str


def _open_folder(root, name):
    folder = root / name
    if name not in {"flagged", "review"} or root.is_symlink() or folder.is_symlink() or not folder.is_dir():
        return {"ok": False, "message": "The private review folder is unavailable."}
    try:
        subprocess.run(["/usr/bin/open", str(folder)], check=True, timeout=5, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        return {"ok": False, "message": "Could not open the review folder in Finder."}
    return {"ok": True, "message": "Opened the private folder in Finder on the Mac."}


def _retry_screening(root):
    # Wake only this instance's existing LaunchAgent. The plugin must never run
    # a script from its writable store or read the operator's source databases.
    instance = root.parents[1].name
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", instance):
        return {"ok": False, "message": "Check the screening job name on the Mac."}
    job = f"gui/{os.getuid()}/studio.protolabs.{instance}.ebay-review"
    try:
        subprocess.run(["/bin/launchctl", "kickstart", job], timeout=5, capture_output=True, check=True)
    except (OSError, subprocess.SubprocessError):
        return {"ok": False, "message": "Check that the eBay review LaunchAgent is loaded on the Mac."}
    return {"ok": True, "message": "Requested a fresh local scan. Merchant will refresh the warning automatically."}


def _read_summary(root, name):
    audit = root / name
    try:
        if not audit.is_symlink() and audit.is_file() and audit.stat().st_size <= 4096:
            data = json.loads(audit.read_bytes())
            if isinstance(data, dict):
                return data
    except (ValueError, OSError):
        pass
    return {}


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
            if flagged:
                return ReviewAlert(
                    f"{flagged} unacknowledged possible account match(es). Compare the flagged identifiers "
                    "privately with your saved records before taking action.",
                    "open-flagged",
                )
            if not count:
                return None
            if self.cfg.get("deletion_auto_review") is not True:
                return ReviewAlert(f"{count} verified eBay deletion notice(s) await manual review.", "open-review")
            # Queue volume changes on every poll. Including it in the warning
            # would reset the operator's dismissal even during the same outage.
            now = time.time()
            held = _read_summary(self.root, "audit.json").get("incomplete")
            overdue = any(now - p.lstat().st_mtime >= 900 for p in self._notices("review"))
            code = _read_summary(self.root, "screen-error.json").get("code")
            if type(held) is int and held > 0:
                # Held notices can be old even while the checker runs normally.
                # A failed or absent job must still offer a retry.
                recent = now - (self.root / "audit.json").lstat().st_mtime < 900
                if not overdue or (recent and code is None):
                    return ReviewAlert(
                        f"The last scan held {held} incomplete notice(s) for private review.", "open-review"
                    )
            if overdue:
                if code == "directory":
                    reason = "Check for unexpected folders in the eBay data directory, then retry."
                elif code == "stores":
                    reason = "Check local files and permissions, then retry."
                else:
                    reason = "Retry the local check or inspect the scheduled job."
                return ReviewAlert(f"Automatic deletion screening has stalled. {reason}", "retry-screening")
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
    report = registry.report_setup_gap
    actions = "action" in inspect.signature(report).parameters

    def show(message, action=None):
        if actions and message and action:
            report("deletion", message, action=action)
        else:
            report("deletion", message)

    settings = {"kind": "plugin_config", "label": "Open eBay settings", "fields": ["client_id", "client_secret"]}
    if not (cfg.get("client_id") and cfg.get("client_secret")):
        show("Enter production App ID and Cert ID to verify queued eBay deletion notices.", settings)
        return
    relay = Relay(root, cfg)
    stop = asyncio.Event()
    refresh = asyncio.Event()
    loop = None
    current_step = None
    labels = {}
    register = getattr(registry, "register_setup_step", None)
    if actions and register and sys.platform == "darwin":
        register("open-flagged", lambda: _open_folder(root, "flagged"))
        register("open-review", lambda: _open_folder(root, "review"))
        labels.update({"open-flagged": "Open matches on Mac", "open-review": "Open review on Mac"})

        def retry():
            if stop.is_set() or loop is None:
                return {"ok": False, "message": "Wait for Merchant to finish starting, then retry."}
            result = _retry_screening(root)
            if result["ok"]:
                # Give launchd time to acquire the queue lock. ReviewBusy below
                # keeps checking until the independent checker releases it.
                if current_step == "retry-screening":
                    show("Waiting for the local deletion check to finish…")
                    result["pending"] = True
                loop.call_soon_threadsafe(loop.call_later, 5, refresh.set)
            return result

        if cfg.get("deletion_auto_review") is True:
            register("retry-screening", retry)
            labels["retry-screening"] = "Retry screening"

    async def poll():
        nonlocal loop, current_step
        loop = asyncio.get_running_loop()
        while not stop.is_set():
            delay = 300
            try:
                alert = await asyncio.to_thread(relay.status)
            except ReviewBusy:
                delay = 15
            except sqlite3.Error:
                current_step = None
                if not stop.is_set():
                    show("Could not access the local eBay deletion queue. Check storage and permissions. Will retry.")
            except Exception:
                current_step = None
                if not stop.is_set():
                    show(
                        "Could not verify the eBay deletion inbox. Check connectivity and production app credentials. Will retry.",
                        settings,
                    )
            else:
                if not stop.is_set():
                    current_step = alert.step if alert else None
                    if alert and alert.step in labels:
                        show(alert.message, {"kind": "plugin_setup", "step": alert.step, "label": labels[alert.step]})
                    elif alert and alert.step in {"open-flagged", "open-review"}:
                        folder = root / alert.step.removeprefix("open-")
                        show(f"{alert.message} Open {folder} privately.")
                    else:
                        show(alert.message if alert else None)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(refresh.wait(), timeout=delay)
            refresh.clear()

    def shutdown():
        stop.set()
        refresh.set()

    registry.register_surface(lambda: asyncio.create_task(poll()), stop=shutdown, name="ebay-account-deletion")
