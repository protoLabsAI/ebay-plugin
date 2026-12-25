"""Read a listing in an isolated, hidden target of an already running local Chrome."""

from __future__ import annotations

import json
import re
import socket
import time
from pathlib import Path

import httpx


def _endpoint(profile):
    if not profile:
        raise ValueError("No running eBay browser profile.")
    port, path = (Path(profile).expanduser() / "DevToolsActivePort").read_text().splitlines()
    if (
        not re.fullmatch(r"[0-9]{1,5}", port)
        or not 0 < int(port) <= 65535
        or not re.fullmatch(r"/devtools/browser/[a-fA-F0-9-]{36}", path)
    ):
        raise ValueError("Invalid local browser endpoint.")
    # Older Chrome can silently ignore an unknown 'hidden' option. Fail closed.
    with httpx.Client(trust_env=False, timeout=2) as client:
        protocol = client.get(f"http://127.0.0.1:{port}/json/protocol").raise_for_status().json()
    for domain in protocol["domains"]:
        if domain["domain"] == "Target":
            for command in domain["commands"]:
                if command["name"] == "createTarget" and {"hidden", "background"} <= {
                    p["name"] for p in command.get("parameters", [])
                }:
                    return int(port), path
    raise ValueError("Browser lacks hidden tab support.")


def _read_target(send, url, script, delay):
    target = send("Target.createTarget", dict(url="about:blank", background=True, hidden=True))["targetId"]
    try:
        session = send("Target.attachToTarget", dict(targetId=target, flatten=True))["sessionId"]
        if send("Page.navigate", dict(url=url), session).get("errorText"):
            raise ValueError("Listing navigation failed.")
        time.sleep(delay)
        expression = (
            "location.origin === 'https://www.ebay.com' && !document.hasFocus() && "
            f"document.readyState === 'complete' ? ({script}) : null"
        )
        until = time.monotonic() + 6
        while time.monotonic() < until:
            result = send("Runtime.evaluate", dict(expression=expression, returnByValue=True), session)
            page = result["result"].get("value")
            if isinstance(page, dict):
                return page
            time.sleep(0.35)
        raise TimeoutError("Hidden listing did not load.")
    finally:
        send("Target.closeTarget", dict(targetId=target))


def read_hidden(profile, url, script, delay=1.5):
    """Never launch a browser, select a visible tab, or fall back to one."""
    from .acquisition import SCRIPT

    if script == SCRIPT:
        if not re.fullmatch(
            r"https://www\.ebay\.com/sh/research\?marketplace=EBAY-US&keywords=[a-zA-Z0-9%+_.~-]+&dayRange=30&categoryId=0&tabName=SOLD",
            url,
        ):
            raise ValueError("Expected US Seller Hub sold research.")
        # Metrics are loaded asynchronously. Wait for the table or a verification page.
        script = f"(()=>{{const p={SCRIPT};return p.gate || p.rows.length ? p : null}})()"
    elif not re.fullmatch(r"https://www\.ebay\.com/(?:itm/[0-9]{1,18}|str/[a-zA-Z0-9_-]{1,100}\?_pgn=1)", url):
        raise ValueError("Expected a US listing or storefront.")
    port, path = _endpoint(profile)
    from websockets.sync.client import connect

    # Supply the socket so profile control stays on loopback even with proxy settings.
    with (
        socket.create_connection(("127.0.0.1", port), timeout=2) as sock,
        connect(f"ws://127.0.0.1:{port}{path}", sock=sock, open_timeout=3, close_timeout=1) as ws,
    ):
        seq = 0

        def send(method, params, session=None):
            nonlocal seq
            seq += 1
            request = dict(id=seq, method=method, params=params)
            if session:
                request["sessionId"] = session
            ws.send(json.dumps(request))
            deadline = time.monotonic() + 10
            while (remaining := deadline - time.monotonic()) > 0:
                response = json.loads(ws.recv(timeout=remaining))
                if response.get("id") == seq:
                    if "error" in response:
                        raise ValueError("Hidden browser operation failed.")
                    return response["result"]
            raise TimeoutError("Browser did not respond.")

        return _read_target(send, url, script, delay)
