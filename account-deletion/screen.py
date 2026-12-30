"""Local matching for verified eBay account closures.

Only private review records can move or be removed. Seller, marketplace,
inventory and host stores are read only. A partial scan never clears notices.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import stat
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote_to_bytes

import yaml

_KEYS = {"username", "userId", "eiasToken"}
_NAME = re.compile(r"[a-f0-9]{64}\.json")
# Local copies of agent conversations, tool outputs, exports and backups.
# Never traverse other agents, credentials, installed code or browser profiles.
_TREES = (
    "marketplace",
    "inventory",
    "knowledge",
    "memory",
    "activity",
    "events",
    "audit",
    "notes",
    "workspace",
    "artifact",
    "trajectory",
    "backups",
    "inbox",
    "media",
    "background",
    "tasks",
    "scheduler",
    "decisions",
    "goals",
    "notices",
    "watches",
    "friction",
)
_TEXT = {".json", ".jsonl", ".log", ".txt", ".md", ".csv", ".tsv", ".html", ".yaml", ".yml", ".xml", ".sql"}
_IMAGES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic"}
_LIMIT = 128 * 1024 * 1024
_WORD = b"abcdefghijklmnopqrstuvwxyz0123456789"


class Incomplete(Exception):
    """Stop before making any disposition when coverage cannot be established."""


class UnexpectedDirectory(Incomplete):
    kind = "unexpected directory in the eBay store"


def private_directory(folder):
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or not folder.is_dir():
        raise Incomplete()

    if folder.stat().st_mode & 0o077:
        folder.chmod(0o700)


def _files(folder):
    if folder.is_symlink():
        raise Incomplete()
    for p in folder.iterdir():
        if p.is_symlink():
            raise Incomplete()
        if p.is_dir():
            yield from _files(p)
        elif p.is_file():
            yield p
        else:
            raise Incomplete()


def present(p):
    try:
        p.lstat()
    except FileNotFoundError:
        return False
    if p.is_symlink():
        raise Incomplete()
    return True


def _ebay_files(ebay):
    if ebay.is_symlink():
        raise Incomplete()
    for path in ebay.iterdir():
        if path.name == "account-deletion":
            continue
        if path.is_symlink():
            raise Incomplete()
        if path.is_file():
            yield path
        elif path.name == ".ruff_cache" and path.is_dir():
            # A linter can populate this beside Merchant's listing helpers.
            # Include cache bytes in both the scan and the change snapshot.
            for entry in path.iterdir():
                if entry.is_symlink():
                    raise Incomplete()
                if entry.name in {".gitignore", "CACHEDIR.TAG"} and entry.is_file():
                    yield entry
                elif re.fullmatch(r"[0-9]+(?:[.][0-9]+){2}", entry.name) and entry.is_dir():
                    for record in entry.iterdir():
                        if record.is_symlink() or not record.name.isdecimal() or not record.is_file():
                            raise Incomplete()
                        yield record
                else:
                    raise Incomplete()
        elif path.name == "quick-list" and path.is_dir():
            # Local listing helpers can contain saved values. Never execute them.
            yield from _files(path)
        else:
            # Do not descend into arbitrary directories such as browser profiles.
            raise UnexpectedDirectory()


def sources(base, cfg, inventory):
    """Discover only this agent's designated records. Refuse external locations."""
    market = base / "marketplace"
    stock = base / "inventory"
    ebay = base / "ebay"
    for setting, expected in (
        (cfg.get("history_db"), market / "prices.db"),
        (inventory.get("db_path"), stock / "inventory.db"),
        (inventory.get("workspace_dir"), base / "workspace"),
        (os.getenv("PROTOAGENT_WORKSPACE"), base / "workspace"),
    ):
        if setting and Path(setting).expanduser().absolute() != expected.absolute():
            raise Incomplete()
    required = {market / "prices.db"}
    if inventory or present(stock):
        required.add(stock / "inventory.db")
    if cfg.get("seller_sync"):
        required.add(ebay / "seller-snapshot.json")
    files = set()
    for name in _TREES:
        folder = base / name
        if present(folder):
            files.update(_files(folder))
    files.update(_ebay_files(ebay))
    for p in base.iterdir():
        if p.name.startswith("agent.log") or p.name.endswith((".db", ".sqlite", ".sqlite3")) or ".db." in p.name:
            if p.is_symlink() or not p.is_file():
                raise Incomplete()
            files.add(p)
    if not required <= files:
        raise Incomplete()
    return sorted(files)


def _database(path):
    # Read committed rows (including WAL), not just main-file bytes. No extension
    # loading or application deserialization, including for checkpoint blobs.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        if db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise Incomplete()
        tables = [
            t
            for (t,) in db.execute("""SELECT name FROM pragma_table_list
            WHERE schema='main' AND type IN ('table', 'virtual') AND name NOT LIKE 'sqlite_%'""")
        ]
        required = {"inventory.db": "listings", "prices.db": "deal_alerts"}.get(path.name)
        if not tables or (required and required not in tables):
            raise Incomplete()
        for table in tables:
            query = 'SELECT * FROM "' + table.replace('"', '""') + '"'
            for row in db.execute(query):
                for value in row:
                    if isinstance(value, str):
                        yield value.encode()
                    elif isinstance(value, int):
                        yield str(value).encode()
                    elif isinstance(value, bytes):
                        yield value


def _contents(path):
    name = path.name.lower()
    if name.endswith(("-wal", "-shm", "-journal", ".lock")) or name == ".ds_store":
        return
    if path.is_symlink() or not path.is_file() or path.stat().st_size > _LIMIT:
        raise Incomplete()
    with path.open("rb") as stream:
        header = stream.read(16)
    if path.parent.name == ".ruff_cache" and path.name == "CACHEDIR.TAG":
        if path.read_bytes().strip() != b"Signature: 8a477f597d28d172789f06886806bc55":
            raise Incomplete()
        return
    if (
        path.parent.parent.name == ".ruff_cache"
        and re.fullmatch(r"[0-9]+(?:[.][0-9]+){2}", path.parent.name)
        and name.isdecimal()
    ):
        yield path.read_bytes()
        return
    if header == b"SQLite format 3\0":
        yield from _database(path)
        return
    if path.suffix.lower() in _IMAGES:
        # Original product photos are not a source of eBay account fields.
        return
    if name.endswith((".db", ".sqlite", ".sqlite3")) or ".db." in name:
        raise Incomplete()
    if path.suffix.lower() in {".py", ".js", ".cjs", ".mjs"}:
        data = path.read_bytes()
        data.decode("utf8")
        if b"\0" in data:
            raise Incomplete()
        yield data
        return
    if path.suffix.lower() not in _TEXT and not name.startswith("agent.log") and path.suffix:
        raise Incomplete()
    data = path.read_bytes()
    if path.suffix.lower() == ".json":
        raw = json.loads(data)
        if name == "seller-snapshot.json":
            seller = raw["data"]["seller"]["username"]
            if not isinstance(seller, str) or not seller.strip():
                raise Incomplete()
        data = json.dumps(raw, ensure_ascii=False).encode()
    else:
        data.decode("utf8")
    yield data


def _blocks(files):
    # Bound the amount of in-memory customer content. Decode URL-escaped
    # identifiers in exports, including seller profile links.
    buf = bytearray()
    for path in files:
        for raw in _contents(path):
            if len(raw) > _LIMIT:
                raise Incomplete()
            if b"%" in raw:
                decoded = unquote_to_bytes(raw)
                if decoded != raw:
                    buf.extend(decoded)
                    buf.append(0)
            if b"\\u00" in raw:
                buf.extend(re.sub(rb"\\u00([0-7][0-9a-fA-F])", lambda m: bytes([int(m[1], 16)]), raw))
                buf.append(0)
            buf.extend(raw)
            buf.append(0)
            if len(buf) >= 2**20:
                yield bytes(buf).lower()
                buf.clear()
    if buf:
        yield bytes(buf).lower()


def _contains(block, needle, username):
    start = 0
    while (i := block.find(needle, start)) >= 0:
        end = i + len(needle)
        if not username or ((not i or block[i - 1] not in _WORD) and (end == len(block) or block[end] not in _WORD)):
            return True
        start = i + 1
    return False


def _notice(path):
    if not _NAME.fullmatch(path.name) or path.is_symlink():
        return None
    meta = path.stat()
    if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_size > 65536:
        return None
    data = json.loads(path.read_bytes())
    if set(data) != {"eventDate", "identifiers"} or not datetime.fromisoformat(data["eventDate"]).tzinfo:
        return None
    ids = data["identifiers"]
    if set(ids) != _KEYS:
        return None
    if any(
        not isinstance(s, str) or not s.isascii() or not s.isprintable() or not s.strip() or s != s.strip()
        for s in ids.values()
    ):
        return None
    return meta, [(s.lower().encode(), k == "username") for k, s in ids.items()]


def classify(folder, files):
    """No writes. Return candidates only after every required store was readable."""
    candidates = {}
    invalid = 0
    for path in folder.iterdir():
        if not path.name.endswith(".json"):
            continue
        try:
            parsed = _notice(path)
        except (ValueError, TypeError, KeyError, AttributeError):
            parsed = None
        if parsed:
            candidates[path] = parsed
        else:
            invalid += 1
    matched = {}
    if candidates:
        if not files:
            raise Incomplete()
        for block in _blocks(files):
            for path, (_, keys) in list(candidates.items()):
                if any(_contains(block, needle, user) for needle, user in keys):
                    matched[path] = candidates.pop(path)
    return candidates, matched, invalid


def atomic(path, data):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
            tmp = Path(output.name)
            json.dump(data, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(tmp, path)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def _unchanged(path, meta):
    current = path.lstat()
    if (
        not os.path.samestat(current, meta)
        or current.st_mtime_ns != meta.st_mtime_ns
        or current.st_ctime_ns != meta.st_ctime_ns
        or current.st_size != meta.st_size
    ):
        raise Incomplete()


def screen(root, files, *, config_path=None, config_bytes=None):
    """Keep candidate matches until human review, even if a later scan would miss them."""
    review = root / "review"
    flagged = root / "flagged"
    private_directory(review)
    private_directory(flagged)
    report = root / "audit.json"
    totals = {"cleared": 0, "flagged": 0}
    if present(report):
        previous = json.loads(report.read_bytes())
        for k in totals:
            if type(previous[k]) is not int or previous[k] < 0:
                raise Incomplete()
            totals[k] = previous[k]
    # Recheck the primary stores and any active WAL files before disposition.
    stores = [root.parent, root.parents[1] / "marketplace", root.parents[1] / "inventory"]

    def snapshot():
        state = {}
        for store in stores:
            if not present(store):
                continue
            paths = _ebay_files(store) if store == root.parent else store.iterdir()
            for path in paths:
                if path.name.endswith("-shm"):
                    continue
                meta = path.lstat()
                if path.name.endswith("-wal") and not meta.st_size:
                    continue
                state[path] = meta.st_mtime_ns, meta.st_size, meta.st_ino
        return state

    before = snapshot()
    # A helper created after source discovery must wait for a fresh scan.
    if any(path.is_relative_to(root.parent) and path not in files for path in before):
        raise Incomplete()
    cleared, matched, invalid = classify(review, files)
    if before != snapshot():
        raise Incomplete()
    if config_path is not None and config_path.read_bytes() != config_bytes:
        raise Incomplete()
    for path, (meta, _) in matched.items():
        _unchanged(path, meta)
        if present(flagged / path.name):
            raise Incomplete()
    for path, (meta, _) in cleared.items():
        _unchanged(path, meta)
    for path in matched:
        path.rename(flagged / path.name)
        totals["flagged"] += 1
    if invalid:
        totals["incomplete"] = invalid
    # Preflight private audit storage before clearing any files.
    totals["last_scan_utc"] = datetime.now(UTC).isoformat(timespec="seconds")
    atomic(report, totals)
    try:
        for path, (meta, _) in cleared.items():
            _unchanged(path, meta)
            path.unlink()
            totals["cleared"] += 1
    finally:
        if cleared:
            atomic(report, totals)
    return sum(p.name.endswith(".json") for p in flagged.iterdir()), invalid


def run(base, apply=False):
    if not apply:
        return _run(base, False)
    # Share only a fixed category with the receiver. Never copy a filename,
    # exception string or identifier into a setup warning.
    root = base / "ebay" / "account-deletion"
    issue = root / "screen-error.json"
    if any(p.is_symlink() for p in (base, root.parent, root, issue)):
        raise Incomplete()
    try:
        result = _run(base, True)
    except Exception as exc:
        if root.is_dir():
            code = "directory" if isinstance(exc, UnexpectedDirectory) else "stores"
            atomic(issue, {"code": code})
        raise
    issue.unlink(missing_ok=True)
    return result


def _run(base, apply):
    root = base / "ebay" / "account-deletion"
    pending = root / "review"
    if any(p.is_symlink() for p in (base, root.parent, root, pending, root / "receiver.lock")):
        raise Incomplete()
    config_path = base / "config" / "langgraph-config.yaml"
    config_bytes = config_path.read_bytes()
    config = yaml.safe_load(config_bytes)
    cfg = config["ebay"]
    if apply and cfg.get("deletion_auto_review") is not True:
        return "Automatic screening is disabled."
    if not present(pending):
        return "No pending notices."
    with closing(sqlite3.connect(root / "receiver.lock", timeout=60)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        if not any(p.name.endswith(".json") for p in pending.iterdir()):
            return "No pending notices."
        files = sources(base, cfg, config.get("inventory", {}))
        if not apply:
            cleared, matched, invalid = classify(pending, files)
            return f"Dry run. Would clear {len(cleared)}, flag {len(matched)} and hold {invalid} incomplete."
        flagged, invalid = screen(root, files, config_path=config_path, config_bytes=config_bytes)
        return f"Screened. {flagged} flagged, {invalid} incomplete."


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("instance", type=Path)
    parser.add_argument(
        "--apply", action="store_true", help="Apply decisions when explicitly enabled in this instance."
    )
    args = parser.parse_args()
    try:
        print(run(args.instance.absolute(), args.apply))
    except Exception:
        parser.exit(1, "Screening incomplete. Check the configured stores and permissions. Retry or review manually.\n")
