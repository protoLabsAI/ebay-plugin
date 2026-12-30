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
    assert "Compare" in relay.status().message
    first.with_suffix(".ack").touch()
    assert relay.status() is None and first.read_text() == "{}"
    monkeypatch.setattr(relay, "drain", lambda: 2)
    assert "2 verified" in relay.status().message
    (flagged / "second.json").touch()
    assert "1 unacknowledged" in relay.status().message


def test_mac_actions_target_only_the_private_queue_and_existing_job(tmp_path, monkeypatch):
    from ebay_plugin import deletion

    root = tmp_path / "merchant-001" / "ebay" / "account-deletion"
    root.mkdir(parents=True)
    (root / "flagged").mkdir()
    calls = []
    monkeypatch.setattr(deletion.subprocess, "run", lambda cmd, **kw: calls.append(cmd))
    assert deletion._open_folder(root, "flagged")["ok"]
    assert calls == [["/usr/bin/open", str(root / "flagged")]]
    (root / "review").symlink_to(tmp_path)
    assert not deletion._open_folder(root, "review")["ok"]
    assert len(calls) == 1
    assert deletion._retry_screening(root)["ok"]
    assert calls[-1][:2] == ["/bin/launchctl", "kickstart"]
    assert calls[-1][-1].endswith("/studio.protolabs.merchant-001.ebay-review")


def test_banner_retry_wakes_scheduler_and_clears_after_recovery(tmp_path, monkeypatch):
    from ebay_plugin import deletion

    root = tmp_path / "account-deletion"
    root.mkdir()
    (root / "relay.json").write_text(json.dumps({"endpoint": "https://hook.test.workers.dev/", "secret": "private"}))
    monkeypatch.setitem(sys.modules, "graph", SimpleNamespace(sdk=SimpleNamespace(plugin_store=lambda **kw: tmp_path)))
    monkeypatch.setattr(deletion.sys, "platform", "darwin")
    states = iter([deletion.ReviewAlert("Screening stalled", "retry-screening"), None])
    monkeypatch.setattr(Relay, "status", lambda self: next(states))
    calls, steps, reports, surface = [], {}, [], {}
    monkeypatch.setattr(deletion.subprocess, "run", lambda cmd, **kw: calls.append(cmd))

    async def exercise():
        changed = asyncio.Event()

        def report(key, message, action=None):
            reports.append((key, message, action))
            changed.set()

        registry = SimpleNamespace(
            plugin_id="ebay",
            register_surface=lambda start, stop, name: surface.update(start=start, stop=stop),
            report_setup_gap=report,
            register_setup_step=steps.__setitem__,
        )
        register_relay(registry, {"client_id": "app", "client_secret": "secret", "deletion_auto_review": True})
        task = surface["start"]()
        await asyncio.wait_for(changed.wait(), timeout=2)
        changed.clear()
        action = reports[-1][-1]
        assert action == {"kind": "plugin_setup", "step": "retry-screening", "label": "Retry screening"}
        assert steps[action["step"]]()["pending"]
        assert reports[-1][2] is None and "Waiting" in reports[-1][1]
        changed.clear()
        await asyncio.wait_for(changed.wait(), timeout=8)
        assert len(calls) == 1 and reports[-1] == ("deletion", None, None)
        surface["stop"]()
        await asyncio.wait_for(task, timeout=1)

    asyncio.run(exercise())
