"""Signed deliveries exercise the optional relay through the polling surface."""

import asyncio
import base64
import json
import sys
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from ebay_plugin.deletion import Relay, register_relay


@pytest.mark.parametrize("digest", [hashes.SHA1(), hashes.SHA256()])
def test_drain_preserves_outage_backlog_and_only_routes_verified_deliveries(tmp_path, monkeypatch, digest):
    (tmp_path / "relay.json").write_text(
        json.dumps({"endpoint": "https://hook.test.workers.dev/notify", "secret": "private"})
    )
    relay = Relay(tmp_path, {"client_id": "app", "client_secret": "appsecret"})
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    payload = json.dumps(
        {
            "metadata": {"topic": "MARKETPLACE_ACCOUNT_DELETION"},
            "notification": {"notificationId": "delivery", "data": {"userId": "demo"}},
        },
        indent=2,
    )
    signed = key.sign(payload.encode(), ec.ECDSA(digest))
    header = {"kid": "demo", "alg": "ecdsa", "signature": base64.b64encode(signed).decode().rstrip("=")}
    signature = base64.b64encode(json.dumps(header).encode()).decode()
    queue = [
        {"id": "1", "signature": signature, "raw": payload},
        {"id": "2", "signature": signature, "raw": payload.replace("demo", "other").replace("delivery", "another")},
    ]
    available = False

    def respond(request):
        auth = request.headers["Authorization"]
        if request.url.host == "hook.test.workers.dev":
            assert auth == "Bearer private"
            if request.method == "DELETE":
                assert set(request.url.params.get_list("id")) == {"1", "2"}
                assert len(list((tmp_path / "review").glob("*.json"))) == 1
                queue.clear()
                return httpx.Response(204)
            return httpx.Response(200, json=queue)
        assert request.url.host == "api.ebay.com"
        if request.url.path.endswith("/token"):
            assert auth.startswith("Basic ")
            return httpx.Response(200, json={"access_token": "from-ebay", "expires_in": 7200})
        assert auth == "Bearer from-ebay" and request.url.path == "/commerce/notification/v1/public_key/demo"
        if not available:
            return httpx.Response(503)
        return httpx.Response(
            200, json={"algorithm": "ECDSA", "digest": digest.name.upper(), "key": pem.decode().replace("\n", "")}
        )

    original = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
    with pytest.raises(httpx.HTTPStatusError):
        relay.drain()
    assert len(queue) == 2 and not (tmp_path / "review").exists()
    available = True
    assert relay.drain() == 1 and not queue
    (review,) = (tmp_path / "review").glob("*.json")
    assert json.loads(review.read_bytes())["identifiers"] == {"userId": "demo"}


def test_polling_surface_reports_setup_and_stops_after_a_check(tmp_path, monkeypatch):
    sdk = SimpleNamespace(plugin_store=lambda **kwargs: tmp_path)
    monkeypatch.setitem(sys.modules, "graph", SimpleNamespace(sdk=sdk))
    gaps, surfaces = [], []

    def register(start, *, stop, name):
        surfaces.append((start, stop))

    def report(key, message):
        gaps.append((key, message))
        if surfaces:
            surfaces[0][1]()

    registry = SimpleNamespace(plugin_id="ebay", register_surface=register, report_setup_gap=report)
    register_relay(registry, {})
    assert not gaps and not surfaces
    root = tmp_path / "account-deletion"
    root.mkdir()
    (root / "relay.json").write_text(
        json.dumps({"endpoint": "https://hook.test.workers.dev/notify", "secret": "local"})
    )
    register_relay(registry, {})
    assert "App ID" in gaps[-1][1] and not surfaces
    monkeypatch.setattr(Relay, "drain", lambda self: 2)

    async def check():
        register_relay(registry, {"client_id": "app", "client_secret": "secret"})
        await asyncio.wait_for(surfaces[0][0](), timeout=5)

    asyncio.run(check())
    assert len(gaps) == 2 and gaps[-1][0] == "deletion" and "2 verified" in gaps[-1][1]


def test_acknowledgement_only_silences_that_flag(tmp_path, monkeypatch):
    (tmp_path / "relay.json").write_text(
        json.dumps({"endpoint": "https://hook.test.workers.dev/notify", "secret": "local"})
    )
    relay = Relay(tmp_path, {})
    monkeypatch.setattr(relay, "drain", lambda: 0)
    flagged = tmp_path / "flagged"
    flagged.mkdir()
    first = flagged / "first.json"
    first.write_text("{}")
    assert "Compare" in relay.status()
    first.with_suffix(".ack").touch()
    assert relay.status() is None and first.read_text() == "{}"
    monkeypatch.setattr(relay, "drain", lambda: 2)
    assert "2 verified" in relay.status()
    (flagged / "second.json").touch()
    assert "1 unacknowledged" in relay.status()
