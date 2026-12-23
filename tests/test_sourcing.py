"""Real SQLite, tool bindings, gated API and mock eBay transport for deal monitoring."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from ebay_plugin import deals, sourcing
from ebay_plugin.extract import Listing
from ebay_plugin.history import PriceHistory
from ebay_plugin.sourcing import Monitor, evaluate, filters, reference
from ebay_plugin.tools import build_tools
from fastapi import FastAPI
from fastapi.testclient import TestClient

SPEC = dict(query="Kit Red", max_total=250, strict=True, us_only=True, all_words=True)


def item(price="244.99", id="123", **opts):
    return (
        dict(
            title="Red Kit Box",
            itemWebUrl="https://www.ebay.com/itm/" + id + "?track=1",
            price={"currency": "USD", "value": price},
            seller={"username": "Merchant"},
            itemLocation={"country": "US"},
            image={"imageUrl": "https://i.ebayimg.com/images/g/abcd/s-l225.jpg"},
            shippingOptions=[{"shippingCost": {"value": "5", "currency": "USD"}}],
            buyingOptions=["FIXED_PRICE"],
        )
        | opts
    )


@pytest.fixture
def live(tmp_path, monkeypatch):
    state = dict(rows=[item()], calls=[], code=200)

    def respond(req):
        if req.method == "POST":
            assert req.url.path.endswith("/oauth2/token")
            return httpx.Response(200, json=dict(access_token="test-app", expires_in=3600))
        assert req.url.path == "/buy/browse/v1/item_summary/search"
        assert req.headers["Authorization"] == "Bearer test-app"
        params = req.url.params
        assert params["sort"] == "newlyListed"
        state["calls"].append(params)
        return httpx.Response(state["code"], json=dict(total=len(state["rows"]), itemSummaries=state["rows"]))

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    cfg = dict(use_browse=True, client_id="test", client_secret="sample", sourcing_minutes=10, deal_notifications=True)
    mon = Monitor(cfg, lambda: tmp_path / "watch.db")
    return mon, state


def test_strict_title_location_total_and_vendor_filters(live):
    mon, state = live
    mon.manage("save", **SPEC, seller="Merchant")
    state["rows"] += [
        item("245", "2"),
        item("199", "3", itemLocation={"country": "GB"}),
        item("120", "4", title="Red Herring"),
        item("200", "5", shippingOptions=[]),
        item("123", "6", seller={"username": "someone"}),
        item("50", "7", buyingOptions=["AUCTION"]),
        item("20", "8", itemLocation={}),
    ]
    r = mon.check()
    assert r["new_alerts"] == 1 and r["checks"][0]["alerts"][0]["total"] == 249.99
    p = state["calls"][0]
    assert "sellers:{merchant}" in p["filter"] and "itemLocationCountry:US" in p["filter"]
    assert p["q"] == "Kit Red"
    assert mon.dashboard()["unread"] == 1


def test_seller_only_checks_and_alerts_across_reload(live):
    mon, state = live
    tool = next(t for t in build_tools(mon.cfg, monitor=mon) if t.name == "ebay_watch")
    first = json.loads(tool.invoke(dict(action="save", seller="Merchant")))
    wid = first["watch_id"]
    assert not first["schedule"]["armed"]
    assert mon.check(due=True)["new_alerts"] == 1
    assert state["calls"][0]["category_ids"] == "0" and "q" not in state["calls"][0]
    mon = Monitor(mon.cfg, mon._path)
    assert not mon.check(due=True)["checks"]
    assert mon.check()["new_alerts"] == 0
    state["rows"] = []
    for _ in range(31):
        mon.check()
    state["rows"] = [item()]
    assert mon.check()["new_alerts"] == 0
    state["rows"] = [item("230")]
    assert mon.check()["checks"][0]["alerts"][0]["previous_low"] == 249.99
    assert mon.manage("alerts")["unread"] == 2
    mon.manage("read", alert_id=1)
    assert mon.manage("alerts")["unread"] == 1
    mon.manage("pause", wid)
    assert mon.check()["paused"] == [wid]
    mon.manage("resume", wid)
    mon.manage("remove", wid)
    assert mon.manage("alerts")["alerts"] == []


def test_failed_check_is_not_empty_and_does_not_leak_or_reset(live):
    mon, state = live
    mon.manage("save", **SPEC)
    mon.check()
    state["code"] = 403
    assert not mon.check()["ok"]
    w = mon.dashboard()["watches"][0]
    assert w["error"] and w["snapshot"]["lowest_total"] == 249.99
    assert "test-app" not in json.dumps(w)
    mon.next_retry = 0
    state["code"] = 200
    assert mon.check()["new_alerts"] == 0
    assert not mon.dashboard()["watches"][0]["error"]


def test_pricing_basis_and_profit_fail_closed(tmp_path):
    path = tmp_path / "comp.db"
    w = filters(**SPEC, discount_pct=40, postage=10, min_profit=30)
    rows = [item("55"), item("55.01", "2")]
    assert evaluate(w, rows, 2, None, {})["needs_reference"]
    store = PriceHistory(path)

    def record(count, rewritten=False):
        offer = Listing("Kit", "url", 90, None, "$", 10, "used", "", True)
        store.record_check(
            "kit red",
            "ebay@www.ebay.com",
            basis="sold",
            condition="any",
            listings=[offer] * count,
            dropped=0,
            meta={"query_rewritten": rewritten},
            url="url",
        )

    record(4)
    assert not reference(w, path)
    record(6, True)
    assert not reference(w, path)
    record(6)
    ref = reference(w, path)
    assert ref["amount"] == 100
    assert not evaluate(w, rows, 2, ref, {})["matches"]
    w["min_profit"] = 1
    (match,) = evaluate(w, rows, 2, ref, {})["matches"]
    assert match["discount_pct"] == 40 and match["profit"] == round(30 - match["fees"], 2)
    w["discount_pct"] = w["min_profit"] = 0
    assert evaluate(w, [item()], 1, ref, {})["matches"]


@pytest.mark.parametrize(
    "kw",
    [
        dict(query=""),
        dict(seller="x},itemLocationCountry:UK"),
        dict(query="k", strict=True),
        dict(query="k", min_profit=20),
        dict(query="k", discount_pct=100),
        dict(query="k", postage=-1),
    ],
)
def test_filter_validation(kw):
    with pytest.raises(ValueError):
        filters(**kw)


def test_poll_without_agent_and_stop(live, monkeypatch):
    mon, state = live
    mon.manage("save", **SPEC)
    notifications = []
    events = []
    surface = {}
    monkeypatch.setattr(sourcing.sys, "platform", "darwin")
    monkeypatch.setattr(sourcing, "desktop", lambda n: notifications.append(n) or True)

    def emit(topic, data):
        events.append((topic, data))

    registry = SimpleNamespace(
        register_surface=lambda start, **kw: surface.update(start=start, **kw),
        emit=emit,
        report_setup_gap=lambda *a: None,
    )

    async def run():
        mon.register(registry)
        task = surface["start"]()
        try:
            for _ in range(150):
                if events:
                    break
                await asyncio.sleep(0.01)
            assert mon.dashboard()["schedule"]["armed"]
            assert mon.check()["new_alerts"] == 0
        finally:
            surface["stop"]()
            await asyncio.wait_for(task, 2)

    asyncio.run(run())
    assert events == [("deals", {"count": 1})] and notifications == [1] and len(state["calls"]) == 2


def test_api_and_card_boundary(live):
    mon, state = live
    app = FastAPI()
    deals.register(SimpleNamespace(register_router=app.include_router), mon)
    c = TestClient(app)
    url = "/api/plugins/ebay/deals"
    assert c.post(url, json={"action": "save", **SPEC}).json()["ok"]
    assert "Kit Red" not in c.get("/plugins/ebay/deals").text
    assert c.post("/plugins/ebay/deals", json={"action": "remove", "watch_id": 1}).status_code == 405
    assert c.get(url).json()["watches"] and not state["calls"]
    assert c.post(url, json={"action": "check"}).json()["new_alerts"] == 1
    props = deals.cards(c.get(url).json())
    assert not deals.validate(props)
    props["offers"][0]["photo"] = "https://wrong.example/image"
    assert deals.validate(props)
    assert c.post(url, json={"action": "save", "unknown": 1}).status_code == 422


def test_storage_fault_is_local_to_one_watch(live, monkeypatch):
    import sqlite3

    mon, state = live
    mon.manage("save", **SPEC)
    mon.manage("save", query="kit")

    def evidence(watch, path):
        if watch["watch_id"] == 1:
            raise sqlite3.OperationalError("private details")

    monkeypatch.setattr(sourcing, "reference", evidence)
    result = mon.check()
    assert not result["ok"] and result["checks"][1]["ok"]
    assert "private details" not in str(result)
    assert "storage" in mon.dashboard()["watches"][0]["error"]
    with pytest.raises(ValueError, match="watch_id"):
        mon.manage("history")


def test_rate_limit_stops_batch_and_manual_retry(live):
    mon, state = live
    mon.manage("save", **SPEC)
    mon.manage("save", query="kit")
    state["code"] = 429
    assert mon.check()["skipped"] == [2]
    assert "cooldown" in mon.check()["error"]
    assert len(state["calls"]) == 1


@pytest.mark.parametrize("action", ["pause", "stop"])
def test_pause_or_stop_during_request_cannot_publish(live, monkeypatch, action):
    mon, state = live
    wid = mon.manage("save", **SPEC)["watch_id"]

    def during(watch):
        if action == "pause":
            mon.manage("pause", wid)
        else:
            mon.stopped.set()
        return [item()], 1

    monkeypatch.setattr(mon.browse, "newest", during)
    assert mon.check()["new_alerts"] == 0
    assert not mon.dashboard()["alerts"]


def test_storage_denial_does_not_leak_database_details(live, monkeypatch):
    mon, _ = live
    app = FastAPI()
    deals.register(SimpleNamespace(register_router=app.include_router), mon)

    def error():
        raise OSError("sensitive path")

    monkeypatch.setattr(mon, "store", error)
    c = TestClient(app)
    url = "/api/plugins/ebay/deals"
    for response in [c.get(url), c.post(url, json={"action": "list"})]:
        assert response.status_code == 503 and "sensitive" not in response.text


def test_notification_failure_preserves_cards(live, monkeypatch):
    mon, _ = live
    gaps = {}
    mon.registry = SimpleNamespace(report_setup_gap=gaps.__setitem__)
    monkeypatch.setattr(sourcing.sys, "platform", "darwin")
    monkeypatch.setattr(sourcing, "desktop", lambda n: False)
    mon.manage("save", **SPEC)
    assert mon.check()["new_alerts"] == 1
    assert gaps["notifications"] and mon.dashboard()["unread"] == 1


def test_watch_excludes_partial_sets_as_title_phrases(live):
    mon, state = live
    tool = next(t for t in build_tools(mon.cfg, monitor=mon) if t.name == "ebay_watch")
    saved = json.loads(
        tool.invoke(
            dict(
                action="save",
                query="Orks Battleforce",
                all_words=True,
                max_total=199.99,
                strict=True,
                us_only=True,
                exclude_phrases="from battleforce, no box, Incomplete, box art",
            )
        )
    )
    assert saved["ok"]
    state["rows"] = [
        item("184", str(i), title=t)
        for i, t in enumerate(
            [
                "Orks Trukk from Battleforce",
                "Orks Battleforce • NO-BOX",
                "Orks Battleforce Incomplete!",
                "Orks Battleforce Box art",
                "Warhammer 40,000 Orks Battleforce Armoured Blitzmob",
                "Orks Battleforce boxed set",
                "Death Guard Battleforce",
            ]
        )
    ]
    result = mon.check()
    assert result["new_alerts"] == 2
    assert {o["item_id"] for o in result["checks"][0]["alerts"]} == {"4", "5"}


def test_staggered_watch_checks_do_not_hide_an_unresolved_error(live):
    mon, state = live
    first = mon.manage("save", **SPEC)["watch_id"]
    state["code"] = 500
    failure = mon._poll_once()
    assert failure
    state["code"] = 200
    mon.manage("save", query="second")
    assert mon._poll_once() == failure
    assert state["calls"][-1]["q"] == "second"
    mon.manage("pause", first)
    assert mon._poll_once() is None
    mon.manage("resume", first)
    assert mon._poll_once() == failure
    assert mon.check(first)["ok"]
    assert mon._poll_once() is None
