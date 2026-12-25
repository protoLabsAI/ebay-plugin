"""Only item-owned bytes may enter the seller's eBay Picture Services account."""

import json
import sys
from types import SimpleNamespace

import httpx
import pytest
from ebay_plugin.tools import build_tools


@pytest.fixture
def upload(monkeypatch):
    def photo(item, pid):
        if item == "SKU" and pid in ("a" * 32, "b" * 32):
            return (b"mockjpeg" + pid.encode(), "image/jpeg")

    sdk = SimpleNamespace(service=lambda key: photo if key == "inventory.item_photo" else None)
    monkeypatch.setitem(sys.modules, "graph", SimpleNamespace(sdk=sdk))
    tool = next(t for t in build_tools(dict(seller_token="secret")) if t.name == "ebay_upload_photos")
    return lambda ids: json.loads(tool.invoke(dict(item_id="SKU", photo_ids=ids)))


def test_upload_returns_only_ordered_eps_links_and_reports_partial_failure(upload, monkeypatch):
    client = httpx.Client
    attempts = []

    def respond(req):
        attempts.append(req)
        assert req.method == "POST" and req.url.host == "apim.ebay.com"
        assert b'name="image"' in req.content and b"mockjpeg" in req.content
        assert req.headers["Authorization"] == "Bearer secret"
        if len(attempts) == 1:
            return httpx.Response(201, json={"imageUrl": "https://i.ebayimg.com/images/g/example/s-l1600.jpg"})
        return httpx.Response(403, text="private details")

    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    assert not upload(["a" * 32, "f" * 32])["ok"] and not attempts
    answer = upload(["a" * 32, "b" * 32])
    assert not answer["ok"] and answer["photo_urls"] == ["https://i.ebayimg.com/images/g/example/s-l1600.jpg"]
    assert answer["failed_photo_id"] == "b" * 32 and len(attempts) == 2
    assert all(x not in str(answer) for x in ("secret", "mockjpeg", "private details"))


@pytest.mark.parametrize("query", ["?set_id=8800005007", "?token=private", ""])
def test_eps_public_image_parameter_and_resource_id(upload, monkeypatch, query):
    client = httpx.Client
    url = "https://i.ebayimg.com/00/s/example/$_1.JPG" + query

    def respond(req):
        return httpx.Response(
            201,
            json={"imageUrl": url},
            headers={"Location": "https://apim.ebay.com/commerce/media/v1_beta/image/demo-123"},
        )

    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    result = upload(["a" * 32])
    assert result["image_ids"] == {"a" * 32: "demo-123"}
    assert result["photo_urls"] == ([] if "token" in query else [url])
    assert "private" not in str(result)
