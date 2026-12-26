"""Exercise the live revision boundary with an in-memory Trading endpoint."""

import json
import sys
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import httpx
import pytest
from ebay_plugin import revisions, tools

ID = "123456789012"
BASE = "https://i.ebayimg.com/images/g/"


@pytest.fixture
def account(monkeypatch):
    state = dict(
        price="40.00",
        kind="FixedPriceItem",
        approved=True,
        own=True,
        changes=[],
        images=["old"],
        title="Kit",
        sku="SKU",
    )

    def respond(req):
        if req.url.host == "apim.ebay.com":
            state["hosted"] = True
            return httpx.Response(201, json=dict(imageUrl=BASE + "new/s-l1600.jpg"))
        method = req.headers["X-EBAY-API-CALL-NAME"]
        if method == "GetMyeBaySelling":
            owner = ID if state["own"] else "987654321"
            data = f"""<ActiveList><PaginationResult><TotalNumberOfEntries>1</TotalNumberOfEntries>
            <TotalNumberOfPages>1</TotalNumberOfPages></PaginationResult>
            <ItemArray><Item><ItemID>{owner}</ItemID></Item></ItemArray></ActiveList>"""
        elif method == "GetItem":
            pics = "".join(
                f"<PictureURL>https://i.ebayimg.com/00/s/example/z/{i}/$_57.JPG?set_id=880000500F</PictureURL>"
                for i in state["images"]
            )
            price = state["price"]
            data = f"""<Item><ItemID>{ID}</ItemID><Title>{state["title"]}</Title><SKU>{state["sku"]}</SKU>
            <Site>US</Site><ListingType>{state["kind"]}</ListingType><Quantity>1</Quantity>
            <PictureDetails>{pics}</PictureDetails><StartPrice currencyID="USD">{price}</StartPrice>
            <SellingStatus><QuantitySold>0</QuantitySold><ListingStatus>Active</ListingStatus>
            <CurrentPrice currencyID="USD">{price}</CurrentPrice></SellingStatus></Item>"""
        else:
            assert method == "ReviseFixedPriceItem"
            node = ET.fromstring(req.content)
            for el in node.iter():
                el.tag = el.tag.split("}")[-1]
            item = node.find("Item")
            state["changes"].append(item)
            if item.find("StartPrice") is not None:
                state["price"] = item.findtext("StartPrice")
            if item.find("PictureDetails") is not None:
                state["images"] = [p.text.split("/")[-2] for p in item.findall("PictureDetails/PictureURL")]
            data = f"<ItemID>{ID}</ItemID>"
        return httpx.Response(200, text=f"<{method}Response><Ack>Success</Ack>{data}</{method}Response>")

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    state["cards"] = []

    def interrupt(card):
        state["cards"].append(card)
        return {"approved": state["approved"]}

    monkeypatch.setitem(sys.modules, "langgraph.types", SimpleNamespace(interrupt=interrupt))
    monkeypatch.setitem(
        sys.modules,
        "graph.middleware.request_context",
        SimpleNamespace(caller_may_approve=lambda: state.get("local", True)),
    )
    monkeypatch.setitem(
        sys.modules,
        "graph.unattended_policy",
        SimpleNamespace(is_unattended_turn=lambda: state.get("unattended", False)),
    )
    monkeypatch.setattr(revisions.seller, "_local_index", lambda: None)
    monkeypatch.setattr(
        revisions.listing_photos, "inventory_photos", lambda sku, ids: [(ids[0], b"data", "image/jpeg")]
    )
    preview, apply = revisions.revision_tools(dict(seller_token="token", allow_live_revisions=True))
    return (
        state,
        lambda **kw: json.loads(preview.invoke(dict(item_id=ID, **kw))),
        lambda key: json.loads(apply.invoke(dict(item_id=ID, preview_id=key))),
    )


def test_revision_disabled_by_default():
    assert "ebay_apply_revision" not in {t.name for t in tools.build_tools({})}


def test_new_cover_retains_existing_photos_and_never_replays(account):
    state, preview, apply = account
    plan = preview(inventory_id="SKU", photo_ids=["b" * 32], make_cover=True)
    assert not state.get("hosted") and not state["changes"]
    assert apply(plan["preview_id"])["verified"]
    assert len(state["cards"]) == 1 and state["cards"][0]["session_allow"] is False
    assert json.loads(state["cards"][0]["detail"])["position"] == "new cover"
    assert state["images"] == ["new", "old"]
    assert not apply(plan["preview_id"])["ok"]
    assert len(state["changes"]) == 1
    assert [n.tag for n in state["changes"][0]] == ["ItemID", "PictureDetails"]


@pytest.mark.parametrize(
    "fail", ["decline", "stale", "wrong_owner", "auction", "changed_picture", "expired", "missing_readback", "success"]
)
def test_live_price_checks_before_and_after(account, fail, monkeypatch):
    state, preview, apply = account
    plan = preview(price=34.95) if fail != "missing_readback" else preview(title="Other")
    if fail == "decline":
        state["approved"] = False
    elif fail == "stale":
        state["price"] = "42"
    elif fail == "auction":
        state["kind"] = "Chinese"
    elif fail == "wrong_owner":
        state["own"] = False
    elif fail == "changed_picture":
        state["images"] = ["other"]
    elif fail == "expired":
        monkeypatch.setattr(revisions.time, "monotonic", lambda: 1e20)
    result = apply(plan["preview_id"])
    assert result["ok"] == (fail == "success")
    assert len(state["changes"]) == int(fail in {"success", "missing_readback"})
    if fail == "success":
        assert result["readback"]["price_cents"] == 3495
        assert [n.tag for n in state["changes"][0]] == ["ItemID", "StartPrice"]


@pytest.mark.parametrize(
    "change",
    [
        dict(price=29, minimum_offer=12, auto_accept=14),
        dict(minimum_offer=40, auto_accept=25),
        dict(title="z" * 81),
        dict(sku="another"),
        dict(inventory_id="other", photo_ids=["d" * 32]),
    ],
)
def test_invalid_live_edits_are_blocked_at_preview(account, change):
    state, preview, _ = account
    assert not preview(**change)["ok"] and not state["changes"]


def test_best_offer_replaces_only_requested_fields(account):
    state, preview, apply = account
    changes = preview(minimum_offer=28, auto_accept=32, description="New & sealed\nBonus")
    assert not apply(changes["preview_id"])["verified"]
    item = state["changes"][0]
    assert item.findtext("Description") == "New &amp; sealed<br>Bonus"
    assert item.findtext("BestOfferDetails/BestOfferEnabled") == "true"
    assert item.findtext("ListingDetails/MinimumBestOfferPrice") == "28.00"
    assert item.findtext("ListingDetails/BestOfferAutoAcceptPrice") == "32.00"


@pytest.mark.parametrize("gate", ["absent", "unattended", "remote"])
def test_approval_unavailable_blocks_live_change(account, gate, monkeypatch):
    state, preview, apply = account
    if gate == "absent":
        monkeypatch.setitem(sys.modules, "langgraph.types", None)
    state.update(local=gate != "remote", unattended=gate == "unattended")
    result = apply(preview(price=22)["preview_id"])
    assert not result["ok"] and not state["cards"] and not state["changes"]
