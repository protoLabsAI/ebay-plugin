import json

import pytest
from ebay_plugin.tools import build_tools


@pytest.fixture
def acquire():
    tool = next(t for t in build_tools({}) if t.name == "ebay_acquisition")
    return lambda **kw: json.loads(tool.invoke(kw))


def test_box_contents_without_prices_never_suggest_an_offer(acquire):
    result = acquire(query="chaos knights", landed=230, budget=2500)
    (box,) = result["boxes"]
    assert [p["quantity"] for p in box["split"]["lines"]] == [1, 4]
    assert box["limit"] is None and box["units"] == 0
    assert len(acquire()["boxes"]) == 7


def read_page(query, price=100, units=10):
    return dict(
        q=query,
        market="EBAY-US",
        tab="SOLD",
        duration="30",
        path="/sh/research",
        rows=[
            [
                f"/itm/{100000000000 + len(query) * 100 + i}",
                "Kit NOS",
                f"${price}.00\nFixed price",
                "$0.00",
                str(units),
                f"${price * units}.00",
                "–",
                "Dec 22, 2026",
            ]
            for i in range(5)
        ],
    )


def price_query(acquire, monkeypatch, query, price, units=10):
    monkeypatch.setattr("ebay_plugin.tools._read_page", lambda *a, **k: read_page(query, price, units))
    data = acquire(action="research", query=query)
    assert acquire(action="screen", query=query, observed=data["observed"], ids=[r["id"] for r in data["rows"]])["ok"]


def test_rank_exclusive_paths_and_limit_boxes_by_slowest_component(acquire, monkeypatch):
    box = acquire(query="helhunt")["boxes"][0]
    price_query(acquire, monkeypatch, box["sealed"]["lines"][0]["query"], 200)
    for line, price in zip(box["split"]["lines"], [160, 50], strict=True):
        price_query(acquire, monkeypatch, line["query"], price)
        import functools

        page = dict(read_page(line["query"], price, 2), duration="7")
        monkeypatch.setattr("ebay_plugin.tools._read_page", functools.partial(lambda p, *a, **k: p, page))
        assert acquire(action="week", query=line["query"])["ok"]
    result = acquire(landed=100, budget=2500)["boxes"][0]
    assert result["best"] == "split"
    assert result["split"]["gross"] == 360 and result["split"]["stress"] == 324
    assert result["split"]["orders"] == 5 and result["units"] == 1
    assert result["limit"] == result["split"]["limit"] < 200
    assert acquire(query="Helhunt", landed=210, budget=2500)["boxes"][0]["units"] == 0


def test_screen_binds_ids_to_live_window_and_excludes_presales(acquire, monkeypatch):
    data = read_page("NOS")
    data["rows"][0][1] = "PRE-ORDER"
    monkeypatch.setattr("ebay_plugin.tools._read_page", lambda *a, **k: data)
    obs = acquire(action="research", query="NOS")
    chosen = dict(action="screen", query="NOS", ids=[x["id"] for x in obs["rows"]])
    assert not acquire(**chosen, observed="old")["ok"]
    assert acquire(**chosen, observed=obs["observed"])["sold"] == 40
    data.update(tab="ACTIVE")
    assert not acquire(action="research", query="NOS")["ok"]
    assert not acquire(**chosen, observed=obs["observed"], landed=-1)["ok"]


def test_collection_and_local_box_agree_on_offer_net_of_order_costs(acquire, monkeypatch):
    price_query(acquire, monkeypatch, "NOS", 100)
    items = [dict(name="Team", quantity=2, query="NOS", postage=6, pack=1, minutes=12)]
    result = acquire(action="collection", items=items, landed=60)
    assert result["ok"]
    # $90 stressed less $13.50 fees, $7 shipment, $4 labor and $2.70 loss reserve per order
    assert result["lot"]["profit"] == 65.60
    assert result["lot"]["limit"] == 98.60
    assert 0 < result["lot"]["opening"] < 98.60
    assert acquire(
        action="save_box", items=items, query="New release", source="https://example.org/info", sealed="New sealed"
    )["ok"]
    assert acquire(query="new release")["boxes"][0]["limit"] == 98.60
    assert not acquire(action="collection", items=items * 2)["ok"]
    assert not acquire(action="collection", items=[dict(items[0], quantity=-1)])["ok"]


def test_view_shell_and_cached_authenticated_route(tmp_path, caplog):
    from types import SimpleNamespace

    from ebay_plugin import deals
    from ebay_plugin.sourcing import Monitor
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    database = tmp_path / "prices.db"
    deals.register(SimpleNamespace(register_router=app.include_router), Monitor({}, lambda: database))
    client = TestClient(app)
    assert client.get("/plugins/ebay/acquisition").status_code == 200
    result = client.get("/api/plugins/ebay/acquisition").json()
    assert result["ok"] and len(result["boxes"]) == 7

    database = tmp_path  # A directory cannot be opened as a SQLite file.
    response = client.get("/api/plugins/ebay/acquisition")
    assert response.status_code == 503
    assert "OperationalError" in caplog.text
    assert str(tmp_path) not in caplog.text + response.text


def test_qty_requires_recent_matches_and_fresh_weekly_screen(acquire, monkeypatch):
    query = "Chaos Knights Helhunt Lance"
    price_query(acquire, monkeypatch, query, 200)

    def quote():
        return acquire(query="Helhunt", landed=65, budget=140)["boxes"][0]

    assert quote()["units"] == 0
    monkeypatch.setattr("ebay_plugin.tools._read_page", lambda *a, **k: dict(read_page(query, 150, 2), duration="7"))
    assert acquire(action="week", query=query)["weekly"] == 10
    result = quote()
    assert result["units"] == 2 and result["sealed"]["gross"] == 150


def test_refresh_rechecks_only_unchanged_screened_listings(acquire, monkeypatch):
    query = "Chaos Knights Helhunt Lance"
    price_query(acquire, monkeypatch, query, 200)

    def revised(browser, url, *args, **kwargs):
        data = read_page(query, 175, 2)
        if "dayRange=7" in url:
            data["duration"] = "7"
        data["rows"][0][1] = "Replacement bits"
        return data

    monkeypatch.setattr("ebay_plugin.tools._read_page", revised)
    refreshed = acquire(action="refresh", query=query)
    assert refreshed["ok"] and refreshed["sold"] == 8 and refreshed["weekly"] == 8
    result = acquire(query="helhunt")["boxes"][0]
    assert result["sealed"]["gross"] == 175


def test_find_by_model_and_reject_expired_checks(acquire, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from ebay_plugin import acquisition

    price_query(acquire, monkeypatch, "Chaos Knights Helhunt Lance", 200)

    class Later(datetime):
        @classmethod
        def now(cls, tz=UTC):
            return datetime.now(tz) + timedelta(days=8)

    monkeypatch.setattr(acquisition, "datetime", Later)
    (box,) = acquire(query="War Dog battleforce")["boxes"]
    assert box["limit"] is None
    assert box["sealed"]["lines"][0]["excluded"] == "stale"


def test_competing_price_can_lower_but_never_raise_evidence(acquire, monkeypatch):
    price_query(acquire, monkeypatch, "NOS", 100)
    for ask, basis in [(58.65, 58.65), (150, 100)]:
        result = acquire(action="collection", items=[dict(name="Kit", query="NOS", price_cap=ask)])
        assert result["lot"]["gross"] == basis


@pytest.mark.parametrize("blocked", [True, False])
def test_listing_research_preserves_native_asks_when_sold_unavailable(monkeypatch, blocked):
    import httpx

    def api(request):
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "app-token", "expires_in": 7200})
        assert "conditions:{NEW}" in request.url.params["filter"]
        offer = dict(
            buyingOptions=["FIXED_PRICE"],
            price=dict(currency="USD", value="38.00"),
            shippingOptions=[dict(shippingCost=dict(currency="USD", value="3.00"))],
            leafCategoryIds=["12345"],
            conditionId="1000",
            itemLocation=dict(country="US"),
            itemWebUrl="https://www.ebay.com/itm/123456789012",
            title="Kit NOS",
        )
        return httpx.Response(200, json=dict(itemSummaries=[offer]))

    def hidden(*args):
        if blocked:
            raise TimeoutError("private browser path")
        return read_page("Kit", 32)

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(api), **kw))
    monkeypatch.setattr("ebay_plugin.background.read_hidden", hidden)
    cfg = dict(use_browse=True, client_id="app", client_secret="secret")
    tool = next(t for t in build_tools(cfg) if t.name == "ebay_listing_research")
    data = json.loads(tool.invoke(dict(query="Kit", condition="new")))
    (match,) = data["active"]["matches"]
    assert match["total"] == 41 and match["category_id"] == "12345" and match["country"] == "US"
    assert match["condition_id"] == "1000"
    if blocked:
        assert not data["sold"]["ok"] and "private" not in str(data) and "rows" not in data["sold"]
    else:
        assert data["sold"]["rows"][0]["item"] == 32 and data["sold"]["rows"][0]["sold"] == 10
