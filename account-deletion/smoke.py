"""Only for the local Wrangler fixture in README.md."""

import base64
import json
import secrets
from hashlib import sha256

import httpx

url = "http://127.0.0.1:18762/test"
token = "dummy-local-test-token-for-test-only"
auth = "local-test"
origin = url.rsplit("/", 1)[0]
with httpx.Client(timeout=10, trust_env=False) as client:
    code = "probe+" + secrets.token_hex(12)
    check = client.get(url, params={"challenge_code": code})
    assert check.status_code == 200, check.status_code
    assert check.json() == {"challengeResponse": sha256((code + token + url).encode()).hexdigest()}
    assert client.get(url).status_code == 400
    assert client.get(origin + "/pending").status_code == 401
    assert client.post(url, json={}).status_code == 412
    print("Challenge matches, invalid challenge, private access and unsigned POST rejected")
    headers = {"Authorization": "Bearer " + auth}

    def get():
        r = client.get(origin + "/pending", headers=headers)
        assert r.status_code == 200, r.status_code
        return r.json()

    probe = {
        "metadata": {"topic": "MARKETPLACE_ACCOUNT_DELETION", "schemaVersion": "1.0"},
        "notification": {"notificationId": code, "data": {"userId": "synthetic-probe"}},
    }
    payload = json.dumps(probe)
    signature = base64.b64encode(
        json.dumps({"alg": "ecdsa", "kid": "probe", "signature": "ZmFrZQ==", "digest": "SHA256"}).encode()
    ).decode()
    for _ in range(2):
        r = client.post(
            url, content=payload, headers={"Content-Type": "application/json", "x-ebay-signature": signature}
        )
        assert r.status_code == 202, r.status_code
    rows = [entry for entry in get() if entry["raw"] == payload]
    assert len(rows) == 1, len(rows)
    assert client.delete(origin + "/pending", params={"id": rows[0]["id"]}, headers=headers).status_code == 204
    assert not any(entry["raw"] == payload for entry in get())
    print("Synthetic unverified delivery queued once, retrieved privately, acknowledged and removed")
