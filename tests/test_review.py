"""Only verified delivery files can be cleared. Matching never edits source records."""

import importlib.util
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from ebay_plugin.deletion import Relay, ReviewBusy

spec = importlib.util.spec_from_file_location("screen", Path(__file__).parents[1] / "account-deletion" / "screen.py")
review = importlib.util.module_from_spec(spec)
spec.loader.exec_module(review)

EVENT = "2026-12-23T17:30:00Z"


def receipt(n):
    return {
        "notificationId": f"event-{n}",
        "eventDate": EVENT,
        "data": {"userId": f"stable-{n}-key", "username": f"shop.{n}.name", "eiasToken": f"token+{n}="},
    }


@pytest.fixture
def agent(tmp_path):
    paths = SimpleNamespace(
        instance_root=tmp_path, store=lambda name: tmp_path / name, workspace_dir=tmp_path / "workspace"
    )
    root = paths.store("ebay") / "account-deletion"
    root.mkdir(parents=True)
    (root / "relay.json").write_text(
        json.dumps({"endpoint": "https://hook.test.workers.dev/notify", "secret": "private"})
    )
    for name in ("marketplace", "inventory", "workspace", "notes", "knowledge"):
        paths.store(name).mkdir()
    with sqlite3.connect(paths.store("marketplace") / "prices.db") as db:
        db.execute("CREATE TABLE deal_alerts(offer TEXT)")
    with sqlite3.connect(paths.store("inventory") / "inventory.db") as db:
        db.execute("CREATE TABLE listings(notes TEXT)")
    relay = Relay(root, {"deletion_auto_review": True})
    return paths, relay


def test_backlog_live_wal_backups_and_scoped_copies(agent):
    paths, relay = agent
    root = relay.root
    for n in range(1, 8):
        relay._save(receipt(n))
    (root.parent / "seller-snapshot.json").write_text(json.dumps({"data": {"seller": {"username": "sHOP.1.Name"}}}))
    with sqlite3.connect(paths.store("inventory") / "inventory.backup-pre.db") as backup:
        backup.execute("CREATE TABLE pastes(body TEXT)")
        backup.execute("INSERT INTO pastes VALUES ('mentions stable-2-key')")
    (paths.workspace_dir / "export.csv").write_text("https://www.ebay.com/usr/shop%2E3%2Ename")
    (paths.store("notes") / "product.md").write_text("owner token+4=")
    (paths.store("knowledge") / "archive.txt").write_text("Seller SHOP.5.NAME!")
    source = paths.store("marketplace") / "prices.db"
    db = sqlite3.connect(source)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("INSERT INTO deal_alerts VALUES (?)", (json.dumps({"seller_name": "shop.6.name"}),))
        db.commit()

        def run():
            return review.screen(root, review.sources(paths.instance_root, {"seller_sync": True}, {}))

        assert run() == (6, 0)
        assert not list((root / "review").iterdir())
        assert db.execute("SELECT count(*) FROM deal_alerts").fetchone() == (1,)
        db.execute("DELETE FROM deal_alerts")
        db.commit()
        relay._save(receipt(6))
        assert run() == (6, 0)
        report = json.loads((root / "audit.json").read_text())
        assert report["cleared"] == 1 and report["flagged"] == 6
        assert set(report) == {"cleared", "flagged", "last_scan_utc"}
    finally:
        db.close()


@pytest.mark.parametrize(
    "damage", ["bad_db", "missing", "invalid_json", "external", "unsupported", "symlink", "corrupt_audit"]
)
def test_partial_or_unsafe_scan_never_clears(agent, damage, tmp_path):
    paths, relay = agent
    root = relay.root
    relay._save(receipt(1))
    (receipt_path,) = (root / "review").glob("*.json")
    original = receipt_path.read_bytes()
    cfg = {}
    if damage == "bad_db":
        (paths.store("inventory") / "inventory.db").write_bytes(b"invalid")
    elif damage == "missing":
        (paths.store("marketplace") / "prices.db").unlink()
    elif damage == "invalid_json":
        (root.parent / "seller-snapshot.json").write_text("{")
    elif damage == "external":
        cfg["history_db"] = str(tmp_path.parent / "external.db")
    elif damage == "unsupported":
        (paths.workspace_dir / "archive.zip").write_bytes(b"not parsed")
    elif damage == "symlink":
        (paths.workspace_dir / "linked").symlink_to(root)
    else:
        (root / "audit.json").write_text("broken")
    with pytest.raises((review.Incomplete, ValueError)):
        review.screen(root, review.sources(paths.instance_root, cfg, {}))
    assert receipt_path.read_bytes() == original


def test_only_complete_private_envelopes_are_eligible(agent):
    paths, relay = agent
    root = relay.root
    review_dir = root / "review"
    relay._save(receipt(1))
    relay._save(dict(receipt(2), data={"userId": "other"}))
    (review_dir / "not-a-receipt.json").write_text("{}")
    (review_dir / ("a" * 64 + ".json")).write_text("broken")
    (review_dir / ("b" * 64 + ".json")).symlink_to(root / "relay.json")
    assert review.screen(root, review.sources(paths.instance_root, {}, {})) == (0, 4)
    assert (root / "relay.json").is_file()
    assert len(list(review_dir.glob("*.json"))) == 4
    assert json.loads((root / "audit.json").read_text())["cleared"] == 1


def test_manual_default_silent_nonmatches_and_stalled_job(agent, monkeypatch):
    paths, relay = agent
    root = relay.root
    relay._save(receipt(1))
    monkeypatch.setattr(Relay, "drain", lambda self: len(list((self.root / "review").glob("*.json"))))
    manual = Relay(root, {})
    assert "1 verified" in manual.status().message

    base = paths.instance_root
    (base / "config").mkdir()
    config = base / "config" / "langgraph-config.yaml"
    config.write_text("ebay: {}")
    assert "disabled" in review.run(base, True)
    config.write_text("ebay: {deletion_auto_review: true}")
    assert "Would clear 1" in review.run(base)
    assert relay.status() is None
    (pending,) = (root / "review").glob("*.json")
    os.utime(pending, (1, 1))
    assert relay.status().step == "retry-screening"
    assert "0 flagged" in review.run(base, True)
    assert relay.status() is None
    (paths.store("notes") / "item.md").write_text(r"Shop\u002E2.name")
    relay._save(receipt(2))
    assert "1 flagged" in review.run(base, True)
    assert "1 unacknowledged possible" in relay.status().message
    assert "No pending" in review.run(base, True)


def test_concurrent_price_change_preserves_receipts(agent, monkeypatch):
    paths, relay = agent
    relay._save(receipt(7))
    original = review.classify

    def change(folder, files):
        result = original(folder, files)
        with sqlite3.connect(paths.store("marketplace") / "prices.db") as db:
            db.execute("INSERT INTO deal_alerts VALUES ('stable-7-key')")
        return result

    monkeypatch.setattr(review, "classify", change)
    with pytest.raises(review.Incomplete):
        review.screen(relay.root, review.sources(paths.instance_root, {}, {}))
    assert len(list((relay.root / "review").glob("*.json"))) == 1


def test_active_screening_defers_delivery_without_reporting_an_ebay_error(agent, monkeypatch):
    _, relay = agent
    monkeypatch.setattr(Relay, "drain", lambda self: 0)
    lock = sqlite3.connect(relay.root / "receiver.lock")
    try:
        lock.execute("BEGIN IMMEDIATE")
        with pytest.raises(ReviewBusy):
            relay.status()
    finally:
        lock.close()
    assert relay.status() is None


def test_quick_list_helpers_are_screened_without_executing_them(agent, monkeypatch):
    paths, relay = agent
    root = relay.root
    helpers = root.parent / "quick-list"
    helpers.mkdir()
    (helpers / ".lock").touch()
    (helpers / "finish.py").write_text("raise RuntimeError('stable-1-key')")
    nested = helpers / "scripts"
    nested.mkdir()
    script = nested / "test-editor.cjs"
    script.write_text("throw Error('shop.2.name')")
    for n in (1, 2, 3):
        relay._save(receipt(n))

    def run():
        return review.screen(root, review.sources(paths.instance_root, {}, {}))

    unsafe = nested / "other.py"
    unsafe.symlink_to(root / "relay.json")
    with pytest.raises(review.Incomplete):
        run()
    unsafe.unlink()
    unsafe.write_bytes(b"\0binary")
    with pytest.raises(review.Incomplete):
        run()
    unsafe.unlink()
    original = review.classify

    def change(folder, files):
        result = original(folder, files)
        script.write_text("modified during scan")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(review, "classify", change)
        with pytest.raises(review.Incomplete):
            run()
    assert len(list((root / "review").glob("*.json"))) == 3
    script.write_text("throw Error('shop.2.name')")
    assert run() == (2, 0)
    assert not list((root / "review").glob("*.json"))
    assert json.loads((root / "audit.json").read_text())["cleared"] == 1


def test_ruff_cache_does_not_block_or_hide_records(agent):
    paths, relay = agent
    cache = relay.root.parent / ".ruff_cache"
    version = cache / "0.15.10"
    version.mkdir(parents=True)
    (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55")
    (cache / ".gitignore").write_text("*")
    (version / "123").write_bytes(b"\xff\0stable-1-key")
    relay._save(receipt(1))
    relay._save(receipt(2))

    def run():
        return review.screen(relay.root, review.sources(paths.instance_root, {}, {}))

    unknown = cache / "archive.zip"
    unknown.touch()
    with pytest.raises(review.Incomplete):
        run()
    unknown.unlink()
    link = version / "234"
    link.symlink_to(relay.root / "relay.json")
    with pytest.raises(review.Incomplete):
        run()
    link.unlink()
    assert run() == (1, 0)
    assert json.loads((relay.root / "audit.json").read_text())["cleared"] == 1
    (relay.root.parent / "browser-profile").mkdir()
    with pytest.raises(review.Incomplete):
        run()


def test_queue_growth_does_not_create_new_warnings_and_held_cases_are_separate(agent, monkeypatch):
    paths, relay = agent
    monkeypatch.setattr(relay, "drain", lambda: len(relay._notices("review")))
    relay._save(receipt(1))
    for p in relay._notices("review"):
        os.utime(p, (1, 1))
    stalled = relay.status()
    assert stalled.step == "retry-screening"
    assert "stalled" in stalled.message and str(paths.instance_root) not in stalled.message
    relay._save(receipt(2))
    for p in relay._notices("review"):
        os.utime(p, (1, 1))
    assert relay.status() == stalled
    relay._save(dict(receipt(3), data={"userId": "incomplete"}))
    assert review.screen(relay.root, review.sources(paths.instance_root, {}, {})) == (0, 1)
    assert relay.status().step == "open-review"
    assert "incomplete" in relay.status().message
    relay._save(receipt(4))
    assert "1 incomplete" in relay.status().message


def test_stalled_reason_is_private_and_resets_on_recovery(agent, monkeypatch):
    paths, relay = agent
    root = relay.root
    base = paths.instance_root
    (base / "config").mkdir()
    (base / "config/langgraph-config.yaml").write_text("ebay: {deletion_auto_review: true}")
    folder = root.parent / "private-browser-profile"
    folder.mkdir()
    relay._save(receipt(5))
    monkeypatch.setattr(relay, "drain", lambda: len(relay._notices("review")))
    (pending,) = relay._notices("review")
    os.utime(pending, (1, 1))
    with pytest.raises(review.Incomplete):
        review.run(base, True)
    issue = root / "screen-error.json"
    assert json.loads(issue.read_bytes()) == {"code": "directory"}
    alert = relay.status()
    assert "unexpected folders" in alert.message and "private-browser" not in alert.message
    assert pending.is_file()
    folder.rmdir()
    assert "0 flagged" in review.run(base, True)
    assert relay.status() is None and not issue.exists()


def test_held_notice_does_not_mask_subsequent_checker_failure(agent, monkeypatch):
    paths, relay = agent
    root = relay.root
    base = paths.instance_root
    (base / "config").mkdir()
    (base / "config/langgraph-config.yaml").write_text("ebay: {deletion_auto_review: true}")
    relay._save(dict(receipt(1), data={"userId": "incomplete"}))
    monkeypatch.setattr(relay, "drain", lambda: len(relay._notices("review")))
    (pending,) = relay._notices("review")
    os.utime(pending, (1, 1))
    review.run(base, True)
    assert relay.status().step == "open-review"
    unsupported = root.parent / "browser-profile"
    unsupported.mkdir()
    with pytest.raises(review.UnexpectedDirectory):
        review.run(base, True)
    assert relay.status().step == "retry-screening"
    unsupported.rmdir()
    review.run(base, True)
    assert relay.status().step == "open-review"
    os.utime(root / "audit.json", (1, 1))
    assert relay.status().step == "retry-screening"
    assert pending.is_file()
