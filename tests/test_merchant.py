"""Exercise the registered tools against eBay-shaped responses. No browser, host or live seller."""

import csv
import io
import json
import sys
from types import SimpleNamespace

import httpx
import pytest
from ebay_plugin import tools

_DRAFT = dict(
    title="Team, boxed",
    sku="KIT-1",
    price=22.50,
    price_basis="operator target 2026-12-17",
    condition="Used",
    contents="Two models & bases",
    category_id="12345",
    condition_id="3000",
)
_OFFER = dict(
    title="Team", url="https://www.ebay.com/itm/12?tracking=foo", price="$20", shipping="+$5 delivery", buy_now=True
)
_SEARCH = dict(query="Team", condition="used", max_total=25)


def _build(cfg=None, **kwargs):
    bound = {t.name: t for t in tools.build_tools(cfg or {}, **kwargs)}

    def call(name, **args):
        return json.loads(bound["ebay_" + name].invoke(args))

    return call


@pytest.fixture
def api(monkeypatch):
    original = httpx.Client

    def use(handler):
        monkeypatch.setattr(httpx, "Client", lambda **kw: original(transport=httpx.MockTransport(handler), **kw))

    return use


def test_export_is_one_unpublished_row_without_private_economics():
    files = []

    def save_media(content, mime):
        files.append(content)
        return SimpleNamespace(url="/media/draft.csv")

    call = _build(save_media=save_media)
    preview = call("prepare_listing", **_DRAFT, shipping_cost=4, shipping_charged=0, item_cost=8)
    assert not preview["published"] and preview["estimate_per_unit_before_tax"]["net"] == 7.04
    draft_id = preview["draft_id"]
    assert call("seller_draft", draft_id=draft_id)["state"] == "prepared"
    assert call("seller_draft", draft_id=draft_id, action="submit")["error_kind"] == "seller"
    assert call("seller_draft", draft_id=draft_id, action="export")["csv"].endswith(".csv")
    info, header, row = csv.reader(io.StringIO(files[0].decode()))
    assert info[0].startswith("#INFO") and header[0].startswith("Action(SiteID=US")
    assert row == [
        "Draft",
        "KIT-1",
        "12345",
        "Team, boxed",
        "3000",
        "",
        "Condition: Used<br><br>Two models &amp; bases",
        "FixedPrice",
        "1",
        "22.50",
    ]


@pytest.mark.parametrize(
    "change",
    [
        dict(title="x" * 81),
        dict(price=0),
        dict(contents="<b>used</b>"),
        dict(category_id="bogus"),
        dict(price_basis=" "),
        dict(sku="=cmd"),
        dict(photo_urls=["file:///tmp/private"]),
    ],
)
def test_bad_listing_is_never_staged(change):
    assert _build()("prepare_listing", **(_DRAFT | change))["error_kind"] == "bad_input"


@pytest.mark.parametrize("timeout", [False, True])
def test_submission_retry_only_checks_the_original_seller_hub_task(api, timeout):
    calls = []

    def respond(request):
        path = request.url.path
        calls.append((request.method, path))
        if path.endswith("/token"):
            assert b"grant_type=refresh_token" in request.content
            return httpx.Response(200, json={"access_token": "seller"})
        assert request.headers["Authorization"] == "Bearer seller"
        if path.endswith("/task"):
            assert json.loads(request.content) == {"feedType": "FX_DRAFT", "schemaVersion": "1.0"}
            return httpx.Response(202, headers={"location": "/sell/feed/v1/task/task-1"})
        if path.endswith("/upload_file"):
            assert b"\r\nDraft,KIT-1," in request.content
            if timeout:
                raise httpx.ReadTimeout("uncertain upload")
            return httpx.Response(200)
        return httpx.Response(
            200,
            json={
                "feedType": "FX_DRAFT",
                "taskId": "task-1",
                "status": "COMPLETED",
                "uploadSummary": {"successCount": 1, "failureCount": 0},
            },
        )

    api(respond)
    cfg = {"seller_token": "private", "seller_refresh": True, "client_id": "app", "client_secret": "secret"}
    call = _build(cfg)
    draft = call("prepare_listing", **_DRAFT)
    assert "estimate_per_unit_before_tax" not in draft
    action = dict(draft_id=draft["draft_id"], action="submit")
    sent = call("seller_draft", **action)
    assert sent["ok"] is not timeout and not sent.get("draft_created") and sent["task_id"] == "task-1"
    again = _build(cfg)
    assert again("prepare_listing", **_DRAFT)["draft_id"] == action["draft_id"]
    assert again("seller_draft", **action)["draft_created"]
    assert [c for c in calls if not c[1].endswith("/token")] == [
        ("POST", "/sell/feed/v1/task"),
        ("POST", "/sell/feed/v1/task/task-1/upload_file"),
        ("GET", "/sell/feed/v1/task/task-1"),
    ]


def test_browse_excludes_auctions_unknown_delivery_and_mixed_currency(api):
    def respond(request):
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "app-token", "expires_in": 7200})
        assert request.headers["X-EBAY-C-ENDUSERCTX"] == "contextualLocation=country%3DUS%2Czip%3D02111"
        assert "conditions:{USED}" in request.url.params["filter"]
        offer = {
            "buyingOptions": ["FIXED_PRICE"],
            "price": {"currency": "USD", "value": "18.90"},
            "shippingOptions": [{"shippingCost": {"currency": "USD", "value": "1.99"}}],
            "title": "Team",
        }
        variants = [
            {},
            {"buyingOptions": ["AUCTION"]},
            {"shippingOptions": []},
            {"price": {"currency": "GBP", "value": "5"}},
            {"itemGroupType": "SELLER_DEFINED_VARIATIONS"},
        ]
        return httpx.Response(
            200,
            json={
                "itemSummaries": [
                    offer | v | {"itemWebUrl": f"https://www.ebay.com/itm/{i}"} for i, v in enumerate(variants)
                ]
            },
        )

    api(respond)
    result = _build(dict(use_browse=True, client_id="app", client_secret="secret", delivery_zip="02111"))(
        "find_deals", **_SEARCH
    )
    assert result["match_count"] == 1 and result["matches"][0]["total"] == 20.89


def test_api_denial_does_not_leak_credentials_or_fall_back(api):
    api(lambda request: httpx.Response(403, text="sensitive"))
    result = _build(dict(use_browse=True, client_id="app", client_secret="sensitive"))("find_deals", **_SEARCH)
    assert result["error_kind"] == "browse" and "sensitive" not in str(result)


def test_browser_deals_include_shipping_filter_bad_rows_and_reject_rewrites(monkeypatch):
    variants = [
        {},
        dict(price="$19.99", shipping="Free delivery"),
        dict(price="$20.01"),
        dict(shipping=""),
        dict(auction=True),
        dict(price="$1 to $12"),
        dict(shipping="+C $2 shipping"),
        dict(buy_now=False),
    ]
    rows = [_OFFER | v | {"url": f"https://www.ebay.com/itm/{i + 11}"} for i, v in enumerate(variants)]
    page = {"found_container": True, "rows": [*rows, _OFFER]}

    def read(browser, url, *args):
        assert "LH_BIN=1" in url and "LH_ItemCondition=4" in url
        return page

    monkeypatch.setattr(tools, "_read_page", read)
    call = _build()
    result = call("find_deals", **_SEARCH)
    assert [o["total"] for o in result["matches"]] == [19.99, 25]
    page["query_rewritten"] = True
    assert call("find_deals", **_SEARCH)["error_kind"] == "page"


def test_watch_survives_reload_alerts_once_and_skips_after_wall(monkeypatch):
    page = {"found_container": True, "rows": [dict(_OFFER)]}
    monkeypatch.setattr(tools, "_read_page", lambda *a: page)
    jobs = {}

    def schedule(prompt, cron, **kwargs):
        jobs[kwargs["job_id"]] = prompt
        return {"ok": True}

    sdk = SimpleNamespace(schedule_recurring=schedule, cancel_scheduled=lambda job_id, **kw: jobs.pop(job_id, None))
    monkeypatch.setitem(sys.modules, "graph", SimpleNamespace(sdk=sdk))
    cfg = {"watch_cron": "0 9 * * *"}
    call = _build(cfg)
    saved = call("watch", action="save", **_SEARCH)
    wid = saved["watch_id"]
    assert saved["schedule"]["armed"] and len(jobs) == 1
    assert call("watch", action="save", **(_SEARCH | {"query": " TEAM "}))["watch_id"] == wid
    assert call("watch", action="check")["checks"][0]["alerts"][0]["reason"] == "new match"
    call = _build(cfg)
    assert not call("watch", action="check")["checks"][0]["alerts"]
    page["rows"][0]["price"] = "$18"
    alert = call("watch", action="check")["checks"][0]["alerts"][0]
    assert alert["total"] == 23 and alert["previous_low"] == 25
    assert not call("watch", action="pause", watch_id=wid)["schedule"]["armed"] and not jobs
    assert call("watch", action="check")["paused"] == [wid]
    call("watch", action="resume", watch_id=wid)
    other = call("watch", action="save", query="next", max_total=30)
    page["challenge"] = True
    failed = call("watch", action="check")
    assert not failed["ok"] and failed["skipped"] == [other["watch_id"]]
    assert len(call("watch", action="history", watch_id=wid)["readings"]) == 3
    call("watch", action="remove", watch_id=wid)
    assert not call("watch", action="history", watch_id=wid)["ok"]


def test_legacy_batch_skips_a_native_filter_and_keeps_basic_watches(monkeypatch):
    call = _build(dict(use_browse=True, sourcing_minutes=5))
    assert call("watch", action="save", query="kit", us_only=True)["ok"]
    legacy = _build()
    legacy("watch", action="save", **_SEARCH)
    monkeypatch.setattr(tools, "_fetch", lambda *a, **k: ([], 0, dict(query_rewritten=False, headline_count=0)))
    result = legacy("watch", action="check")
    assert not result["checks"][0]["ok"] and result["checks"][1]["ok"]


def test_listing_accepts_inventory_copy_without_repeating_the_condition():
    result = _build()(
        "prepare_listing",
        **(_DRAFT | dict(condition="New", condition_id="1000", contents="Condition: New in box.\n\nOne kit.")),
    )
    assert result["draft"]["description"] == "Condition: New in box.\n\nOne kit."


def test_failed_legacy_task_reports_the_row_error_without_reupload(api):
    def respond(request):
        if request.url.path.endswith("/task"):
            return httpx.Response(202, headers={"location": "/sell/feed/v1/task/old"})
        if request.url.path.endswith("/upload_file"):
            return httpx.Response(200)
        assert request.method == "GET"
        if request.url.path.endswith("/download_result_file"):
            return httpx.Response(
                200,
                content=b'Line Number,ErrorCode,ErrorMessage,Private\r\n3,BAF.Error.5,"Invalid action, Draft",private-data\r\n',
            )
        return httpx.Response(
            200,
            json=dict(
                taskId="old",
                feedType="FX_LISTING",
                status="COMPLETED_WITH_ERROR",
                uploadSummary={"successCount": 0, "failureCount": 1},
            ),
        )

    api(respond)
    call = _build({"seller_token": "token"})
    draft_id = call("prepare_listing", **_DRAFT)["draft_id"]
    call("seller_draft", draft_id=draft_id, action="submit")
    result = call("seller_draft", draft_id=draft_id)
    assert not result["ok"] and not result["draft_created"] and result["success_count"] == 0
    assert result["errors"] == [{"code": "BAF.Error.5", "message": "Invalid action, Draft"}]
    assert "private-data" not in str(result)


def test_locate_requires_a_submission_and_uses_saved_sku_and_title(monkeypatch, tmp_path):
    import sqlite3
    from contextlib import closing

    from ebay_plugin import background

    checks = []

    def locate(profile, sku, title):
        checks.append((profile, sku, title))
        return {"loaded": True, "matches": 1}

    monkeypatch.setattr(background, "locate_draft", locate)
    path = tmp_path / "drafts.db"
    call = _build({"profile": "test-profile", "history_db": str(path)})
    draft_id = call("prepare_listing", **_DRAFT)["draft_id"]
    assert "Only submitted" in call("seller_draft", draft_id=draft_id, action="locate")["error"]
    assert not checks
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE seller_drafts SET task='submitted' WHERE id=?", (draft_id,))
    result = call("seller_draft", draft_id=draft_id, action="locate")
    assert result["folder_check"]["matches"] == 1 and result["published"] is False
    assert checks == [("test-profile", _DRAFT["sku"], _DRAFT["title"])]


@pytest.mark.parametrize("feed,created", [("FX_LISTING", True), ("FX_DRAFT", False), ("FX_DRAFT", True)])
def test_policy_actions_require_confirmed_draft_and_verify_by_reopening(api, monkeypatch, feed, created):
    from ebay_plugin import background, draft_policies

    def respond(request):
        path = request.url.path
        if path.endswith("/task"):
            return httpx.Response(202, headers={"location": "/sell/feed/v1/task/one"})
        if path.endswith("/upload_file"):
            return httpx.Response(200)
        assert path.endswith("/task/one") and request.method == "GET"
        return httpx.Response(
            200,
            json=dict(
                feedType=feed,
                taskId="one",
                status="COMPLETED" if created else "QUEUED",
                uploadSummary={"successCount": int(created)},
            ),
        )

    api(respond)
    calls = []

    def locate(profile, sku, title):
        assert (profile, sku, title) == ("profile", _DRAFT["sku"], _DRAFT["title"])
        return {"matches": 1, "draftId": "123456"}

    def editor(profile, ref, sku, title, shipping, returns, apply, postal, place, packed, **kwargs):
        assert (ref, shipping, returns) == ("123456", "Ground", "No returns")
        calls.append(kwargs.get("mode", "settings") if apply else "read")
        if apply:
            return {"attempted": True}
        return dict(
            shipping_available=True,
            return_available=True,
            shipping_match="shipping" in calls,
            return_match="settings" in calls,
            price_in_editor="19.99",
            price_match=kwargs["price"] == "19.99",
            fixed_price=True,
            quantity_match=True,
        )

    monkeypatch.setattr(background, "locate_draft", locate)
    monkeypatch.setattr(draft_policies, "check", editor)
    call = _build(
        dict(
            seller_token="private", profile="profile", draft_shipping_policy="Ground", draft_return_policy="No returns"
        )
    )
    draft_id = call("prepare_listing", **_DRAFT)["draft_id"]

    def run(action):
        return call("seller_draft", draft_id=draft_id, action=action)

    assert not run("apply_policies")["ok"]
    assert run("submit")["state"] == "submitted"
    status = run("status")
    assert not calls
    result = run("apply_policies")
    if not created or feed != "FX_DRAFT":
        assert not calls and not result["ok"]
        return
    assert "apply_policies" in status["next_step"]
    assert result["ok"] and result["policies_verified"] and not result["published"]
    assert calls == ["read", "settings", "read", "shipping", "read"]
    assert run("verify_policies")["policies_verified"] and calls[-2:] == ["read", "read"]


@pytest.mark.parametrize(
    "failure",
    ["missing", "duplicate", "conflict", "unsaved", "timeout", "partial", "missing_shipping", "missing_return"],
)
def test_policy_failure_never_reports_verified(monkeypatch, failure):
    from ebay_plugin import background, draft_policies

    cfg = {"profile": "profile", "draft_shipping_policy": "Ground", "draft_return_policy": "No returns"}
    if failure == "partial":
        del cfg["draft_return_policy"]
    match = {"matches": 2 if failure == "duplicate" else 1, "draftId": None if failure == "missing" else "123456"}
    monkeypatch.setattr(background, "locate_draft", lambda *a: match)
    calls = []

    def editor(*args, **kwargs):
        calls.append(args[6])
        if failure == "timeout":
            raise TimeoutError("private error")
        if failure == "conflict":
            return {"error": "Conflict", "conflict": True}
        return dict(
            shipping_match=False,
            shipping_available=failure != "missing_shipping",
            return_available=failure != "missing_return",
            return_match=args[6],
            price_in_editor="21.00",
            fixed_price=True,
            quantity_match=True,
        )

    monkeypatch.setattr(draft_policies, "check", editor)
    result = draft_policies.reconcile(cfg, "sku", "title", True)
    assert "error" in result and not result.get("policies_verified") and "private" not in str(result)
    if failure in ("partial", "missing", "duplicate"):
        assert calls == []
    elif failure == "unsaved":
        assert calls == [False, True, False]
    else:
        assert calls == [False]


@pytest.mark.parametrize("weight, dims", [(1, None), (0, [1, 2, 3]), (4, [1, 2]), (4, [1, 2, 0]), (-2, [1, 2, 3])])
def test_package_needs_measured_pair(weight, dims):
    result = _build()("seller_draft", draft_id=1, action="apply_policies", packed_oz=weight, package_inches=dims)
    assert not result["ok"] and "packed_oz" in result["error"]


@pytest.mark.parametrize("postal,package_ok", [(True, True), (False, True), (True, False)])
def test_reopened_draft_must_match_origin_and_package(monkeypatch, postal, package_ok):
    from ebay_plugin import background, draft_policies

    monkeypatch.setattr(background, "locate_draft", lambda *a: {"matches": 1, "draftId": "123456"})
    calls = []

    def editor(*args, **kwargs):
        calls.append(args[6])
        assert args[7:] == ("02111", "Boston, MA", [2, 4, 15, 8, 4])
        return dict(shipping_match=True, return_match=True, ship_from_verified=postal, package_verified=package_ok)

    monkeypatch.setattr(draft_policies, "check", editor)
    cfg = dict(
        draft_shipping_policy="Ground",
        draft_return_policy="No returns",
        draft_ship_from_zip="02111",
        draft_ship_from_city="Boston, MA",
    )
    result = draft_policies.reconcile(cfg, "SKU", "title", False, draft_policies.package(36, [15, 8, 4]))
    assert calls == [False] and result["policies_verified"]
    if postal and package_ok:
        assert result["packed_oz"] == 36 and result["package_inches"] == [15, 8, 4]
    else:
        assert result["error"] and "packed_oz" not in result


@pytest.mark.parametrize("outcome", ["stale", "changed_cover", "partial", "ok", "refusal"])
def test_append_to_existing_gallery_requires_reopened_originals(monkeypatch, tmp_path, outcome):
    import sqlite3
    from contextlib import closing

    from ebay_plugin import background, draft_policies, listing_photos

    path = tmp_path / "test.db"
    call = _build(dict(profile="test", history_db=str(path)))
    draft = call("prepare_listing", **_DRAFT)["draft_id"]
    changes = []
    ids = ["a" * 32, "b" * 32]
    gallery = ["cover"]

    def editor(*args, **kw):
        if args[6]:
            assert kw["old_photos"] == gallery and kw["mode"] == "photo"
            if outcome == "refusal":
                return dict(error="Gallery changed. No upload.", upload_started=False)
            changes.append(kw["image"])
            if outcome == "partial" and len(changes) == 2:
                raise TimeoutError()
            gallery.append(f"pic{len(changes)}")
            if outcome == "changed_cover":
                gallery.reverse()
            return {"attempted": True}
        return dict(
            gallery=gallery.copy(),
            photo_count=len(gallery),
            price_in_editor="25.00",
            fixed_price=True,
            quantity_match=True,
        )

    monkeypatch.setattr(background, "locate_draft", lambda *a: dict(matches=1, draftId="123456"))
    monkeypatch.setattr(draft_policies, "check", editor)
    monkeypatch.setattr(
        listing_photos, "inventory_photos", lambda sku, selected: [(pid, pid.encode(), "image/png") for pid in selected]
    )

    def upload(**opts):
        return call("draft_photos", draft_id=draft, sku=_DRAFT["sku"], **opts)

    assert not upload()["ok"]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE seller_drafts SET task='sent' WHERE id=?", (draft,))
    assert upload()["photo_count"] == 1 and not changes
    result = upload(photo_ids=ids, expected_count=0 if outcome == "stale" else 1)
    if outcome == "refusal":
        assert result["error"] == "Gallery changed. No upload." and not changes
        outcome = "ok"
        result = upload(photo_ids=ids, expected_count=1)
    assert result["ok"] == (outcome == "ok")
    assert result["verified_photo_ids"] == ids[: {"ok": 2, "partial": 1}.get(outcome, 0)]
    assert len(changes) == {"ok": 2, "partial": 2, "changed_cover": 1, "stale": 0}[outcome]
    if outcome == "ok":
        assert not upload(photo_ids=ids, expected_count=3)["ok"] and len(changes) == 2


def test_competition_includes_only_ebay_reference_images(monkeypatch):
    from unittest.mock import Mock

    from ebay_plugin import browse, comparison

    url = "https://i.ebayimg.com/images/g/aBc~123/s-l225.jpg"
    rows = [
        dict(
            itemId=f"v1|{i}|0",
            title="Sample",
            buyingOptions=["FIXED_PRICE"],
            price=dict(currency="USD", value="2.50"),
            itemLocation=dict(country="US"),
            image=photo,
        )
        for i, photo in enumerate([dict(imageUrl=url), None, dict(imageUrl=url.replace(".com/", ".com.example/"))], 1)
    ]
    client = Mock(enabled=True)
    client._search.return_value = rows, len(rows)
    monkeypatch.setattr(browse, "Browse", lambda cfg: client)
    monkeypatch.setattr(comparison, "own_listings", lambda cfg: [])
    result = _build()("compare_listings", queries=["example", "sample"])
    assert [r.get("comparison_image_url") for r in result["matches"]] == [url, None, None]


@pytest.mark.parametrize(
    "problem,state",
    [
        ("none", "prepared"),
        ("live", "active_or_title_conflict"),
        ("partial", "partial_folder"),
        ("duplicate", "identity_conflict"),
    ],
)
def test_audit_never_clears_partial_or_conflicting_drafts(monkeypatch, tmp_path, problem, state):
    from ebay_plugin import background, comparison

    call = _build({"history_db": str(tmp_path / "audit.db")})
    number = call("prepare_listing", **_DRAFT)["draft_id"]
    row = dict(sku="kit-1", title="Other", item_id="123")
    monkeypatch.setattr(comparison, "own_listings", lambda cfg: [row] if problem == "live" else [])
    monkeypatch.setattr(
        background,
        "_connect",
        lambda *a: dict(complete=problem != "partial", rows=[row] if problem == "duplicate" else []),
    )
    result = call("draft_audit", draft_ids=[number])["drafts"][0]
    assert result["state"] == state and result["can_submit"] == (problem == "none")
