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


def test_draft_check_uses_only_fixed_folder_and_stored_values(monkeypatch):
    from ebay_plugin import background

    def read(profile, url, script, delay):
        assert url == "https://www.ebay.com/sh/lst/drafts"
        assert '["SKU", "Box \\"A\\""]' in script
        assert ".click(" not in script
        return {"loaded": True, "matches": 0}

    monkeypatch.setattr(background, "_connect", read)
    assert background.locate_draft("profile", "SKU", 'Box "A"')["matches"] == 0


@pytest.mark.parametrize("response", [None, {}, {"imageUrl": "https://example.com/photo.jpg"}, "non-json"])
def test_upload_handles_uncertain_responses_without_leaking_data(upload, monkeypatch, response):
    client = httpx.Client

    def respond(req):
        if response is None:
            raise httpx.ReadTimeout("private transport error")
        if isinstance(response, str):
            return httpx.Response(201, text=response)
        return httpx.Response(201, json=response)

    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    answer = upload(["a" * 32])
    assert not answer["ok"] and not answer["photo_urls"]
    assert not any(s in str(answer) for s in ("example.com", "private", "non-json"))


def test_draft_edit_focus_only_on_new_hidden_target(monkeypatch):
    from ebay_plugin import background

    calls = []

    def send(method, params, session=None):
        calls.append(method)
        if method == "Target.createTarget":
            assert params == dict(url="about:blank", background=True, hidden=True)
            return {"targetId": "isolated"}
        if method == "Target.attachToTarget":
            assert params["targetId"] == "isolated"
            return {"sessionId": "hidden"}
        if method == "Target.closeTarget":
            assert params == {"targetId": "isolated"}
            return {}
        assert session == "hidden"
        if method == "Emulation.setFocusEmulationEnabled":
            assert params == {"enabled": True}
            return {}
        if method == "Page.navigate":
            return {}
        assert method == "Runtime.evaluate" and params["awaitPromise"]
        assert "https://www.ebay.com" in params["expression"]
        assert "&& document.hasFocus()" in params["expression"]
        return {"result": {"value": {"attempted": True}}}

    monkeypatch.setattr(background.time, "sleep", lambda t: None)
    assert background._read_target(
        send, "https://www.ebay.com/sl/list?mode=AddItem&draft_id=123456", "true", 0, draft_edit=True
    )["attempted"]
    assert calls[-1] == "Target.closeTarget" and calls.count("Runtime.evaluate") == 1


def test_editor_limits_navigation_and_serializes_text(monkeypatch):
    from ebay_plugin import background, draft_policies

    def connect(profile, url, script, delay, *, draft_edit):
        assert url == "https://www.ebay.com/sl/list?mode=AddItem&draft_id=123456"
        assert 'u.searchParams.get("mode") === "AddItem"' in script
        assert "save?.type !== 'button'" in script and "Save for later" in script
        assert 'A \\"box\\"' in script
        assert not draft_edit
        return {"shipping_match": False}

    monkeypatch.setattr(background, "_connect", connect)
    for invalid in ["", "123456&mode=ReviseItem", "123456/path", "１２３４５６"]:
        with pytest.raises(ValueError):
            draft_policies.check("profile", invalid, "sku", "title", "Ground", "None", True)
    assert not draft_policies.check("profile", "123456", "sku", 'A "box"', "Ground", "None", False)["shipping_match"]
