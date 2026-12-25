"""Native watches use exact, matched volume tiers and quantity-specific shipping."""

import json
from types import SimpleNamespace

import httpx
import pytest
from ebay_plugin import deals
from ebay_plugin.sourcing import Monitor
from ebay_plugin.tools import build_tools
from ebay_plugin.volume import ITEM_JS, STORE_JS
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture
def setup(tmp_path, monkeypatch):
    url = "https://www.ebay.com/itm/100"
    row = dict(
        title="Kit",
        itemWebUrl=url,
        itemId="v1|100|0",
        listingMarketplaceId="EBAY_US",
        seller={"username": "Shop"},
        itemLocation={"country": "US"},
        price={"currency": "USD", "value": "204.00"},
        buyingOptions=["FIXED_PRICE"],
        shippingOptions=[dict(shippingCost=dict(currency="USD", value="0.00"))],
    )
    availability = dict(
        estimatedAvailabilityStatus="IN_STOCK", estimatedRemainingQuantity=4, deliveryOptions=["SHIP_TO_HOME"]
    )
    shipping = dict(shippingCost=dict(value="2.00", currency="USD"), quantityUsedForEstimate=2)
    detail = dict(row, shippingOptions=[shipping], estimatedAvailabilities=[availability])
    page = dict(
        url=url,
        canonical=url,
        store="/str/shop",
        price="US $204.00/ea",
        qty="4 available",
        tiers=[
            "Buy 1\n$204.00/ea\nBuy 1 for $204.00",
            "Buy 2\n$189.72/ea\nBuy 2 for $189.72 each one",
            "4 or more for $180.00/ea",
        ],
    )
    calls = []

    def transport(req):
        if req.url.path.endswith("/token"):
            return httpx.Response(200, json=dict(access_token="token", expires_in=3600))
        assert req.method == "GET"
        if req.url.path.endswith("/search"):
            return httpx.Response(200, json=dict(total=1, itemSummaries=[row]))
        assert req.url.path.endswith("/get_item_by_legacy_id")
        assert req.url.params["legacy_item_id"] == "100"
        assert req.url.params["quantity_for_shipping_estimate"] in {"2", "3", "4"}
        return httpx.Response(200, json=detail)

    def read(target, script):
        calls.append(target)
        if script == ITEM_JS:
            assert target == url
            return page
        assert script == STORE_JS and target == "https://www.ebay.com/str/shop?_pgn=1"
        return dict(url=target, loaded=True, offers={"100": 7})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(transport), **kw))
    mon = Monitor(
        dict(use_browse=True, client_id="test", client_secret="test", sourcing_minutes=5), lambda: tmp_path / "test.db"
    )
    tool = next(t for t in build_tools(mon.cfg, monitor=mon) if t.name == "ebay_watch")
    mon.volume.read = read
    return SimpleNamespace(**locals())


def test_quote_stock_teaser_and_quantity_shipping(setup):
    s = setup

    def quote(n):
        return json.loads(s.tool.invoke(dict(action="quote", item_id="100", bulk_quantity=n)))["volume"]

    s.availability["estimatedRemainingQuantity"] = 1
    held = quote(2)
    assert held["advertised_up_to_pct"] == 7 and not held["verified"] and "total" not in held
    s.availability["estimatedRemainingQuantity"] = 4
    assert not quote(3)["verified"]
    assert not quote(4)["verified"]
    s.shipping["quantityUsedForEstimate"] = 4
    assert quote(4)["order_total"] == 722


@pytest.mark.parametrize(
    "change", ["stock", "limit", "teaser", "wrong_page", "changed", "auction", "usd", "shipping", "wall", "variation"]
)
def test_uncertain_quantity_never_suppresses_valid_single(setup, change):
    s = setup
    if change == "stock":
        s.availability.pop("estimatedRemainingQuantity")
    elif change == "limit":
        s.detail["quantityLimitPerBuyer"] = 1
    elif change == "teaser":
        s.page["tiers"] = ["Save up to 7% when you buy more"]
    elif change == "wrong_page":
        s.page["canonical"] = "https://www.ebay.com/itm/200"
    elif change == "changed":
        s.page["price"] = "US $189.72/ea"
    elif change == "auction":
        s.detail["buyingOptions"] = ["AUCTION"]
    elif change == "usd":
        s.shipping["shippingCost"]["currency"] = "CAD"
    elif change == "shipping":
        s.shipping["quantityUsedForEstimate"] = 1
    elif change == "variation":
        s.detail["itemId"] = "v1|100|1"
    else:
        s.page.clear()
    s.mon.manage("save", query="kit", bulk_quantity=2)
    r = s.mon.check()["checks"][0]
    assert r["ok"] and r["alert_count"] == 1 and r["alerts"][0]["total"] == 204
    assert not r["volume"]["verified"]


def test_bulk_can_cross_ceiling_and_has_independent_low(setup, monkeypatch):
    s = setup
    app = FastAPI()
    deals.register(SimpleNamespace(register_router=app.include_router), s.mon)
    api = TestClient(app)
    path = "/api/plugins/ebay/deals"

    def post(**body):
        return api.post(path, json=body).json()

    wid = post(action="save", query="Kit", strict=True, max_total=190.72)["watch_id"]
    assert not s.mon.check()["new_alerts"] and not s.calls
    assert post(action="volume", watch_id=wid, bulk_quantity=2)["ok"]
    assert not s.mon.check()["new_alerts"]
    s.shipping["shippingCost"]["value"] = "1.98"
    # A different watch has independent sampling and alert state.
    second = post(action="save", query="Other", max_total=191, bulk_quantity=2)["watch_id"]
    result = s.mon.check(second)["checks"][0]
    offer = result["alerts"][0]
    assert offer["quantity"] == 2 and offer["total"] == 190.71 and offer["order_total"] == 381.42
    assert offer["item_savings"] == 28.56
    props = deals.cards(api.get(path).json())
    assert not deals.validate(props) and props["offers"][0]["quantity"] == 2
    props["offers"][0]["quantity"] = 1
    assert deals.validate(props)
    assert s.mon.check(second)["checks"][0]["volume"]["checked"] == 0
    post(action="volume", watch_id=second, bulk_quantity=0)
    assert not s.mon.check(second)["new_alerts"]
    third = post(action="save", query="fresh", bulk_quantity=2)["watch_id"]
    assert s.mon.check(third)["new_alerts"] == 2
    assert s.mon.check(third)["new_alerts"] == 0
    assert len([u for u in s.calls if "/str/" in u]) == 1
    assert (
        s.mon.store().candidates(
            123,
            [{"item_id": "99", "seller_name": "x", "total": 3}, {"item_id": "100", "seller_name": "shop", "total": 9}],
        )[0]["item_id"]
        == "100"
    )


def test_optional_store_and_stale_listing_do_not_pause_other_checks(setup, monkeypatch):
    s = setup
    v = s.mon.volume
    v.read = lambda url, script: s.page if script == ITEM_JS else {"loaded": False}
    store = s.mon.store()
    assert v.inspect(store, "100", 2)["verified"] and not v.retry
    wid = s.mon.manage("save", query="kit", bulk_quantity=2)["watch_id"]
    offers = [dict(item_id=i, seller_name="shop", total=int(i)) for i in ("100", "101")]

    def inspect(store, item, qty, offer):
        if item == "100":
            v._page("https://www.ebay.com/itm/100", ITEM_JS)
        return dict(item_id=item, stock_ok=True, verified=True)

    monkeypatch.setattr(v, "inspect", inspect)
    v.read = lambda url, script: {}
    result = v.sample(store, store.list(wid)[0], offers)
    assert result["item_id"] == "101" and result["verified"] and result["failed"] == 1
    assert not v.retry and not store.candidates(wid, offers)
    v.read = lambda url, script: {"wall": True}
    with pytest.raises(ValueError):
        v._page("https://www.ebay.com/itm/100", ITEM_JS)
    assert v.retry


def test_quantity_edit_during_check_does_not_set_watch_error(setup):
    s = setup
    wid = s.mon.manage("save", query="kit", bulk_quantity=2)["watch_id"]

    def edit(target, script):
        s.mon.manage("volume", wid, bulk_quantity=0)
        return dict(s.page, store="")

    s.mon.volume.read = edit
    assert s.mon.check()["skipped"] == [wid]
    assert not s.mon.store().active_error() and not s.mon.dashboard()["alerts"]


def test_quote_with_best_offer_label(setup):
    setup.page["price"] = "US $204.00/eaor Best Offer"
    quote = setup.tool.invoke(dict(action="quote", item_id="100", bulk_quantity=2))
    assert json.loads(quote)["volume"]["order_total"] == 381.44


def test_closed_profile_never_starts_browser_or_loses_singles(setup, monkeypatch):
    from ebay_plugin import tools

    calls = []
    monkeypatch.setattr(tools, "_read_page", lambda *a, **kw: calls.append("visible"))
    monkeypatch.setattr(tools, "Browser", lambda **kw: SimpleNamespace())
    build_tools(setup.mon.cfg, monitor=setup.mon)
    setup.mon.manage("save", query="kit", bulk_quantity=2)
    check = setup.mon.check()["checks"][0]
    assert not calls
    assert check["alert_count"] == 1 and check["volume"]["failed"] == 1


@pytest.mark.parametrize("error", [True, False])
def test_isolated_hidden_target_always_closed(error):
    from ebay_plugin.background import _read_target

    calls = []

    def send(method, params, session=None):
        calls.append(method)
        if method == "Target.createTarget":
            assert params == dict(url="about:blank", background=True, hidden=True)
            return {"targetId": "ours"}
        if method == "Target.attachToTarget":
            assert params == dict(targetId="ours", flatten=True)
            return {"sessionId": "reader"}
        if method == "Target.closeTarget":
            assert params == {"targetId": "ours"}
            return {}
        assert session == "reader"
        if method == "Page.navigate":
            if error:
                raise TimeoutError
            return {}
        assert method == "Runtime.evaluate"
        return {"result": {"value": {"price": "US $204.00"}}}

    if error:
        with pytest.raises(TimeoutError):
            _read_target(send, "https://www.ebay.com/itm/100", ITEM_JS, 0)
    else:
        assert _read_target(send, "https://www.ebay.com/itm/100", ITEM_JS, 0)["price"] == "US $204.00"
    assert calls[-1] == "Target.closeTarget"


def test_unsupported_browser_cannot_open_visible_tab(tmp_path, monkeypatch):
    from ebay_plugin.background import read_hidden

    (tmp_path / "DevToolsActivePort").write_text("1234\n/devtools/browser/" + "a" * 36)
    command = dict(name="createTarget", parameters=[dict(name="background")])
    protocol = dict(domains=[dict(domain="Target", commands=[command])])
    monkeypatch.setattr(
        httpx.Client,
        "get",
        lambda *a: httpx.Response(200, json=protocol, request=httpx.Request("GET", "http://localhost")),
    )
    with pytest.raises(ValueError, match="hidden"):
        read_hidden(str(tmp_path), "https://www.ebay.com/itm/100", ITEM_JS)


def test_hidden_research_only_accepts_sold_view_and_preserves_empty_page(monkeypatch):
    from ebay_plugin import acquisition as ac
    from ebay_plugin import background

    url = ac.research_url("test & test")
    with pytest.raises(ValueError, match="US Seller Hub"):
        background.read_hidden("", url.replace("SOLD", "ACTIVE"), ac.SCRIPT)
    with pytest.raises(ValueError, match="profile"):
        background.read_hidden("", url, ac.SCRIPT)

    page = dict(path="/sh/research", market="EBAY-US", q="test & test", tab="SOLD", duration="30", rows=[])

    def send(method, params, session=None):
        return dict(targetId="t", sessionId="s", result=dict(value=page))

    clock = iter([0, 1, 7])
    monkeypatch.setattr(background, "time", SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda seconds: None))
    data = background._read_target(send, url, ac.SCRIPT, 0)
    with pytest.raises(ValueError, match="No usable sold rows"):
        ac.parse("test & test", data, "now")
