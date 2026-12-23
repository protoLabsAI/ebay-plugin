"""Seller reads must stay seller-scoped, complete, and safe to repeat."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import httpx
import pytest
from ebay_plugin import seller as module
from ebay_plugin import seller_api
from ebay_plugin.extract import Listing
from ebay_plugin.history import PriceHistory
from ebay_plugin.seller import Seller, earnings, reconcile
from ebay_plugin.seller_tools import build_seller_tools

PAGING = """<PaginationResult><TotalNumberOfEntries>1</TotalNumberOfEntries>
<TotalNumberOfPages>1</TotalNumberOfPages></PaginationResult>"""
ITEM = """<Item><Title>Red Kit</Title><SKU>A</SKU><ItemID>123</ItemID><QuantityAvailable>1</QuantityAvailable>
<SellingStatus><CurrentPrice currencyID="USD">25.10</CurrentPrice></SellingStatus>
<ListingDetails><StartTime>2020-01-01T00:00:00Z</StartTime></ListingDetails></Item>"""
ORDER = """<Order><OrderID>ORD</OrderID><SellerUserID>shop</SellerUserID><BuyerUserID>SECRET-BUYER</BuyerUserID>
<CreatedTime>{date}</CreatedTime><PaidTime>{date}</PaidTime><OrderStatus>Completed</OrderStatus>
<TransactionArray><Transaction><OrderLineItemID>line</OrderLineItemID><Item><Title>Red Kit</Title><ItemID>123</ItemID></Item>
<QuantityPurchased>2</QuantityPurchased><TransactionPrice currencyID="USD">19.9900</TransactionPrice>
</Transaction></TransactionArray></Order>"""


@pytest.fixture
def account(tmp_path, monkeypatch):
    calls = []
    state = dict(
        order=ORDER.format(date=(datetime.now(UTC) - timedelta(days=10)).isoformat()), paging=PAGING, finance=200
    )

    def handle(req):
        if req.url.path == "/identity/v1/oauth2/token":
            assert b"scope=" not in req.content
            return httpx.Response(200, json={"access_token": "test-access"})
        if req.url.host == "apiz.ebay.com":
            assert req.method == "GET" and req.headers["authorization"] == "Bearer test-access"
            return httpx.Response(
                state["finance"],
                json={
                    "total": 1,
                    "transactions": [
                        dict(
                            amount=dict(value="7.59", currency="USD"),
                            bookingEntry="DEBIT",
                            transactionType="SHIPPING_LABEL",
                            transactionId="tr",
                            transactionDate=datetime.now(UTC).isoformat(),
                            transactionStatus="COMPLETED",
                            buyer="SECRET-BUYER",
                        )
                    ],
                },
            )
        method = req.headers["X-EBAY-API-CALL-NAME"]
        calls.append(method)
        assert req.headers["X-EBAY-API-IAF-TOKEN"] == "test-access"
        assert b"Buyer" not in req.content and b"Address" not in req.content
        if method == "GetOrders":
            assert b"<OrderRole>Seller</OrderRole>" in req.content
            assert b"Order.MonetaryDetails.Refunds.Refund.RefundStatus</OutputSelector>" in req.content
            assert b"Order.TransactionArray.Transaction.ShippedTime</OutputSelector>" in req.content
            fields = PAGING + "<OrderArray>" + state["order"] + "</OrderArray>"
        elif method == "GetUser":
            fields = "<User><UserID>shop</UserID><Email>SECRET-BUYER</Email></User>"
        else:
            assert method == "GetMyeBaySelling"
            item = ITEM.replace("123", "456") if b"<PageNumber>2" in req.content else ITEM
            fields = "<ActiveList>" + state["paging"] + "<ItemArray>" + item + "</ItemArray></ActiveList>"
        return httpx.Response(
            200,
            text=f'<{method}Response xmlns="urn:ebay:apis:eBLBaseComponents"><Ack>Success</Ack>{fields}</{method}Response>',
        )

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(
        module,
        "_local_index",
        lambda: dict(
            items={
                "A": dict(name="Box", quantity=1, status="listed"),
                "B": dict(name="Dice", quantity=2, status="available"),
            },
            links={"123": ["A"]},
            active=["123", "888"],
        ),
    )
    seller = Seller(
        dict(client_id="app", client_secret="test-secret", seller_token="test-refresh", seller_refresh=True), tmp_path
    )
    return seller, calls, state


def test_native_snapshot_paging_privacy_and_tools(account, tmp_path):
    seller, calls, state = account
    state["paging"] = PAGING.replace(">1<", ">2<")
    tools = {t.name: t for t in build_seller_tools(seller, None, "www.ebay.com")}

    def run(name, **kw):
        return json.loads(tools["ebay_" + name].invoke(kw))

    result = run("store")
    assert result["active_listings"] == 2 and result["local_not_live"] == 1
    assert result["sales"]["item_gross_usd"] == 39.98
    assert result["earnings"]["net_activity_usd"] == -7.59
    assert run("my_listings", limit=1)["next_offset"] == 1
    assert run("my_listings", scope="stock_without_match", query="dice")["total"] == 1
    assert run("my_listings", unsold_days=30)["rows"][0]["item_id"] == "456"
    assert run("my_listings", unsold_days=90)["ok"] is False
    assert run("my_sales", query="kit A")["rows"][0]["unit_cents"] == 1999
    assert run("earnings", start="2020-01-01")["ok"] is False
    assert calls == ["GetUser", "GetMyeBaySelling", "GetMyeBaySelling", "GetOrders"]
    raw = (tmp_path / "seller-snapshot.json").read_text()
    for secret in ("SECRET-BUYER", "test-secret", "test-refresh", "test-access"):
        assert secret not in raw
    assert "inventory_id" not in raw


def test_partial_refresh_keeps_prior_cache_and_rejects_another_grant(account):
    seller, _, state = account
    assert not seller.inventory_view()["ok"]
    assert seller.inventory_view(refresh=True)["ok"]
    before = seller._path().read_bytes()
    state["paging"] = PAGING.replace("Entries>1", "Entries>3")
    result = seller.query("store", True)
    assert result["stale"] and "pagination" in result["refresh_error"]
    assert before == seller._path().read_bytes()
    seller.cfg["seller_token"] = "different"
    assert not seller.inventory_view()["ok"]
    assert not seller.query("store")["ok"]


def test_finance_permission_independent_and_wrong_seller_refused(account):
    seller, _, state = account
    state["finance"] = 403
    result = seller.query("store")
    assert result["ok"] and "earnings" not in result and "finance_error" in result
    assert not seller.query("earnings", start="", end="")["ok"]
    state["order"] = state["order"].replace("shop", "elsewhere")
    assert "identity" in seller.query("store", True)["refresh_error"]


@pytest.mark.parametrize(
    "extra",
    [
        "<CancelStatus>CancelClosedNoRefund</CancelStatus>",
        "<MonetaryDetails><Refunds><Refund><RefundStatus>SUCCESS</RefundStatus></Refund></Refunds></MonetaryDetails>",
        "<CancelStatus>CancelRequested</CancelStatus>",
    ],
)
def test_excluded_order_lines(extra):
    node = ET.fromstring(ORDER.format(date="2026-05-01T00:00:00Z").replace("</Order>", extra + "</Order>"))
    assert not list(seller_api._sales([node], "shop"))[0]["comparable"]


def test_conflicting_links_are_not_guessed():
    data = dict(listings=[dict(item_id="1", sku="A")], sales=[])
    reconcile(
        data,
        dict(
            items={"A": dict(quantity=1, status="listed"), "B": dict(quantity=1, status="listed")},
            links={"1": ["B"]},
            active=["1"],
        ),
    )
    assert data["listings"][0]["conflict"] and data["inventory"]["unmatched_listings"] == 1
    assert len(data["inventory"]["stock_without_match"]) == 2


def test_period_ledger_fee_is_included_and_holds_are_visible():
    data = dict(
        history_from="2026-03-01T00:00:00Z",
        as_of="2026-05-30T00:00:00Z",
        transactions=[
            dict(date="2026-05-01T03:00:00Z", kind=kind, cents=cents, status="FUNDS_ON_HOLD", fee_cents=140)
            for kind, cents in (("SALE", 1800), ("REFUND", -120), ("SHIPPING_LABEL", -450), ("PURCHASE", -3300))
        ],
    )
    r = earnings(data, "2026-04-01", "2026-04-30", "America/Los_Angeles")
    assert r["net_activity_usd"] == 12.30 and r["sale_credits_on_hold_usd"] == 18
    assert r["excluded_transactions"] == {"PURCHASE": 1} and r["sale_fees_reported_usd"] == 1.40
    assert earnings(data, "2026-04-01", "2026-04-30", "UTC")["net_activity_usd"] == 0


def test_saved_checks_use_latest_sold_per_site_and_condition(tmp_path):
    history = PriceHistory(tmp_path / "saved.db")
    for basis, domain, price in [("sold", "com", 10), ("sold", "com", 20), ("active", "com", 99), ("sold", "de", 66)]:
        row = Listing("Kit", "url", price, None, "$", 0, "used", "", basis == "sold")
        history.record_check(
            "red kit",
            "ebay@www.ebay." + domain,
            basis=basis,
            condition="used",
            listings=[row],
            dropped=0,
            meta={},
            url="url",
        )
    tool = build_seller_tools(None, lambda: history, "www.ebay.com")[-1]
    checks = json.loads(tool.invoke({"query": "kit RED"}))["checks"]
    assert len(checks) == 1 and checks[0]["sample"][0]["price"] == 20


def test_poll_is_opt_in_and_stoppable(account):
    seller, calls, _ = account
    surfaces = []
    offers = {}
    done = asyncio.Event()
    registry = SimpleNamespace(
        register_surface=lambda start, **kw: surfaces.append((start, kw)),
        register_service=offers.__setitem__,
        report_setup_gap=lambda key, msg: done.set(),
    )
    seller.register(registry)
    assert not surfaces and "seller_snapshot" in offers
    seller.cfg["seller_sync"] = True

    async def run():
        seller.register(registry)
        start, kw = surfaces[0]
        task = start()
        await asyncio.wait_for(done.wait(), timeout=5)
        kw["stop"]()
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(run())
    assert calls and offers["seller_snapshot"]()["ok"]


@pytest.mark.parametrize("target", ["Order", "Transaction"])
def test_shipped_and_refunded_lines(account, target):
    seller, _, state = account
    state["order"] = (
        state["order"]
        .replace(f"</{target}>", f"<ShippedTime>2026-05-01T03:00:00Z</ShippedTime></{target}>")
        .replace(
            "</Order>",
            """<MonetaryDetails><Refunds>
      <Refund><RefundStatus>FAILED</RefundStatus></Refund>
      <Refund><RefundStatus>SUCCESS</RefundStatus></Refund>
    </Refunds></MonetaryDetails></Order>""",
        )
    )
    view = seller.inventory_view(refresh=True)
    line = view["sales"][0]
    assert line["shipped"] and line["refund_flag"] and not line["comparable"]
    assert seller.query("store")["sales"]["item_gross_usd"] == 0


def test_service_registered_even_when_tool_builder_fails(registry, monkeypatch):
    import ebay_plugin
    from ebay_plugin import tools

    services = {}
    registry.register_service = services.__setitem__

    def fail(*a, **kw):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(tools, "build_tools", fail)
    ebay_plugin.register(registry)
    assert "seller_snapshot" in services
    assert not services["seller_snapshot"]()["ok"]


def test_local_view_serves_last_complete_file_while_network_refresh_runs(account, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    seller, _, _ = account
    previous = seller.inventory_view(refresh=True)
    started, resume = threading.Event(), threading.Event()
    original = seller_api.fetch

    def delayed(*args):
        started.set()
        assert resume.wait(timeout=5)
        return original(*args)

    monkeypatch.setattr(seller_api, "fetch", delayed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        poll = pool.submit(seller.query, "store", True)
        try:
            assert started.wait(timeout=2)
            cached = pool.submit(seller.inventory_view).result(timeout=2)
            assert cached["ok"] and cached["as_of"] == previous["as_of"]
        finally:
            resume.set()
        assert poll.result(timeout=5)["ok"]
