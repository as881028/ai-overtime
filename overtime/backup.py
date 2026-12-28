"""Offline backup and quarantined restore for the synthetic environment only."""

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from .api import Service
from .core import UNRESOLVED, UTC, iso, uid
from .lab import Lab
from .storage import Store, encode


FORMAT = "ai-overtime-mock-1"
EXCLUDED = {"sessions", "codes", "devices", "requests", "previews"}
BUCKETS = {"attempts", "calls", "checkpoints", "config", "cycles", "estimates", "events",
           "issues", "jobs", "limits", "mrs", "operations", "prompts", "receipts", "repos",
           "snapshots", "stops", "workers", "totals", "weekly"}
# Copy only the local adapter's loose objects and refs. No hooks, git config,
# remotes, lockfiles, credentials or paths supplied by an archive.
GIT_FILE = re.compile(
    r"[0-9a-f]{64}\.git/(?:HEAD|objects/[0-9a-f]{2}/[0-9a-f]{38}|refs/heads/main|"
    r"refs/heads/ai-overtime/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+|"
    r"refs/mock/(?:state|candidates/[A-Za-z0-9_-]+))")
PENDING = {"running", "blocked", "unknown"}


def _require(ok, code):
    if not ok:
        raise ValueError(code)


def _path(path):
    path = Path(path)
    _require(not path.is_symlink(), "SYMLINK_REJECTED")
    return path.resolve()


def _separate(a, b):
    _require(a != b and a not in b.parents and b not in a.parents, "OVERLAPPING_DIRECTORIES")


def _files(root):
    _require(not root.is_symlink(), "SYMLINK_REJECTED")
    if not root.exists():
        return
    _require(root.is_dir() and not root.is_symlink(), "UNSAFE_DIRECTORY")
    for path in sorted(root.iterdir()):
        _require(not path.is_symlink(), "SYMLINK_REJECTED")
        if path.is_dir():
            yield from _files(path)
        else:
            _require(path.is_file(), "UNSUPPORTED_FILE")
            yield path


def _write(path, raw):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600), "wb") as stream:
        stream.write(raw)


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _database(root, dsn, *, empty=False):
    if dsn:
        import psycopg
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            tables = conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()").fetchall()
            if empty:
                _require(not tables, "TARGET_DATABASE_NOT_EMPTY")
            else:
                _require(("records",) in tables, "SOURCE_DATABASE_NOT_FOUND")
    elif not empty:
        _require((root / "central.sqlite").is_file() and not (root / "central.sqlite").is_symlink(),
                 "SOURCE_DATABASE_NOT_FOUND")
    return Store(root, dsn)


def create(data, backup, dsn=None):
    """Take a logical snapshot while the central service and Bot are offline."""
    data, backup = _path(data), _path(backup)
    _separate(data, backup)
    _require(data.is_dir() and not backup.exists(), "NEED_NEW_BACKUP_DIRECTORY")
    store = _database(data, dsn)
    backup.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=backup.parent) as temp:
        stage = Path(temp)
        digests = {}

        def save(key, raw):
            _write(stage / key, raw)
            digests[key] = _sha(raw)

        with store.transaction() as tx:
            _require(tx["config"].get("meta"), "UNINITIALIZED_DATABASE")
            rows = []
            for bucket, key, body in tx.sql("SELECT bucket,id,body FROM records ORDER BY bucket,id"):
                if bucket in EXCLUDED:
                    continue
                _require(bucket in BUCKETS, "UNSUPPORTED_RECORD_TYPE")
                rows.append([bucket, key, json.loads(body)])
            save("records.json", encode(rows).encode())
            for path in _files(data / "gitlab"):
                relative = path.relative_to(data / "gitlab").as_posix()
                if GIT_FILE.fullmatch(relative):
                    save("gitlab/" + relative, path.read_bytes())
                elif not re.fullmatch(r"[0-9a-f]{64}\.git/(?:config|lab\.lock)", relative):
                    raise ValueError("UNSUPPORTED_GIT_LAYOUT")
        manifest = dict(format=FORMAT, created_at=iso(datetime.now(UTC)), files=digests)
        _write(stage / "manifest.json", encode(manifest).encode())
        stage.rename(backup)
    return {"records": len(rows), "files": len(digests), "created_at": manifest["created_at"]}


def _read(backup):
    paths = {f.relative_to(backup).as_posix(): f for f in _files(backup)}
    _require("manifest.json" in paths and "records.json" in paths, "INCOMPLETE_BACKUP")
    manifest = json.loads(paths.pop("manifest.json").read_bytes())
    _require(manifest["format"] == FORMAT and set(manifest["files"]) == set(paths),
             "INCOMPLETE_BACKUP")
    contents = {}
    for name, path in paths.items():
        raw = path.read_bytes()
        _require(_sha(raw) == manifest["files"][name], "BACKUP_DIGEST_MISMATCH")
        if name != "records.json":
            _require(name.startswith("gitlab/") and GIT_FILE.fullmatch(name[7:]), "INVALID_GIT_FILE")
            if name.endswith("/HEAD"):
                _require(raw == b"ref: refs/heads/main\n", "INVALID_GIT_HEAD")
            if "/refs/" in name:
                _require(re.fullmatch(rb"[0-9a-f]{40}\n", raw), "INVALID_GIT_REF")
        contents[name] = raw
    rows = json.loads(contents.pop("records.json"))
    _require(all(bucket in BUCKETS and isinstance(key, str) and isinstance(value, dict)
                 for bucket, key, value in rows), "INVALID_RECORDS")
    return rows, contents


def _quarantine(ctx):
    ctx.meta.update(generation=uid("gen"), restoring=True)
    ctx.settings.update(enabled=False, version=ctx.settings["version"] + 1)
    for worker in ctx.db["workers"].values():
        worker.update(revoked=True, ready=False, idle=False, reason="STOPPED", snapshot_id=None)
    for repo in ctx.db["repos"].values():
        repo["epoch"] += 1
    # Keep the original trigger history. Unstarted reservations are cancelled
    # below, never counted as real runs. Block automatic catch-up of old slots.
    for cycle in ctx.db["cycles"].values():
        if cycle["mode"] == "scheduled" and not cycle.get("triggered") and cycle["started_at"] <= ctx.ts:
            cycle["suppressed"] = True
    for job in ctx.active_jobs():
        ctx.release(job, "還原後舊執行權已失效", "CANCELLED")
        job.update(checkpoint_id=None, operation_id=None, worker_id=None)
        for change in job["changes"]:
            if change["state"] not in ("PUBLISHED", "FAILED", "SKIPPED", "REVIEWED"):
                change["state"] = "CANCELLED"
    for attempt in ctx.db["attempts"].values():
        if attempt.get("lease_until", "") > ctx.ts:
            attempt["lease_until"] = ctx.ts
        if not attempt.get("ended_at"):
            attempt.update(ended_at=ctx.ts, lease_until=ctx.ts, outcome="CANCELLED")
    for call in ctx.db["calls"].values():
        if call["state"] in UNRESOLVED:
            call["state"] = "unknown"
    for op in ctx.db["operations"].values():
        if op["state"] == "pending":
            op["state"] = "invalidated"
        elif op["state"] == "running":
            op["state"] = "unknown"
    for issue in ctx.db["issues"].values():
        if not issue["resolved"] and issue["rounds"]:
            issue["blocked"] = True
    ctx.control(dict(action="stop", scope="global", target_id="*", reason="離線還原，等待人工核對"),
                "offline-restore")
    ctx.event("離線還原完成，撤銷所有舊裝置及未發佈意圖", level="warning")


def restore(data, backup, dsn=None):
    data, backup = _path(data), _path(backup)
    _separate(data, backup)
    _require(not data.exists() or (data.is_dir() and not any(data.iterdir())), "TARGET_NOT_EMPTY")
    rows, files = _read(backup)
    store = _database(data, dsn, empty=True)
    with store.transaction() as tx:
        _require(tx.sql("SELECT 1 FROM records LIMIT 1").fetchone() is None, "TARGET_DATABASE_NOT_EMPTY")
        for bucket, key, value in rows:
            _require(tx[bucket].get(key) is None, "DUPLICATE_RECORD")
            tx[bucket][key] = value
        for name, raw in files.items():
            _write(data / name, raw)
            if name.endswith("/HEAD"):
                _write((data / name).with_name("config"), b"[core]\n\tbare = true\n")
        ctx = Service(tx, datetime.now(UTC), Lab(data / "gitlab"))
        _quarantine(ctx)
        from .maintenance import prune
        prune(ctx)
        return {"generation": ctx.meta["generation"], "restoring": True, "scheduler_enabled": False}


def acknowledge(data, generation, confirmed=False, dsn=None):
    _require(confirmed is True, "CONFIRMATION_REQUIRED")
    data = _path(data)
    _require(data.is_dir(), "UNKNOWN_DATA_DIRECTORY")
    with _database(data, dsn).transaction() as tx:
        ctx = Service(tx, datetime.now(UTC), Lab(data / "gitlab"))
        _require(ctx.meta["restoring"] and ctx.meta["generation"] == generation, "STALE_GENERATION")
        _require(ctx.stopped() and not ctx.settings["enabled"], "MISSING_RESTORE_STOP")
        _require(not any(c["state"] in UNRESOLVED for c in tx["calls"].values())
                 and not any(op["state"] in PENDING for op in tx["operations"].values()),
                 "UNRESOLVED_OPERATIONS")
        # A lost publish response can leave a remote MR without a SQL row.
        repos = {_sha(key.encode()) + ".git": key for key, _ in tx["repos"].items()}
        expected = dict(tx["mrs"].items())
        for path in ctx.lab.root.glob("*.git"):
            _require(path.name in repos, "UNKNOWN_PROJECT")
            for remote in ctx.lab.list_mrs(repos[path.name]):
                mr = expected.pop(remote["change_id"], None)
                _require(mr and not remote["external"] and all(
                    remote[k] == mr[k] for k in ("repo_id", "head_sha", "iid", "state", "revision_id")),
                    "MR_MISMATCH")
        _require(not expected, "MISSING_MR")
        ctx.meta["restoring"] = False
        ctx.event("管理員已離線核對還原結果，仍維持全域停止與排程停用", actor="offline-restore")
        return {"generation": generation, "restoring": False, "stopped": True, "scheduler_enabled": False}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Offline synthetic backup and restore")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("create", "restore", "acknowledge"):
        sub = commands.add_parser(action)
        sub.add_argument("--data", required=True)
        if action == "acknowledge":
            sub.add_argument("--generation", required=True)
            sub.add_argument("--confirmed", action="store_true", required=True)
        else:
            sub.add_argument("--backup", required=True)
    args = vars(parser.parse_args())
    action = args.pop("action")
    try:
        function = {"create": create, "restore": restore, "acknowledge": acknowledge}[action]
        result = function(dsn=os.environ.get("OVERTIME_DATABASE_URL"), **args)
    except Exception as error:
        # A database driver exception can contain connection settings.
        code = str(error) if isinstance(error, ValueError) and re.fullmatch("[A-Z_]+", str(error)) else type(error).__name__
        parser.exit(1, f"Offline {action} failed ({code})\n")
    print(encode(result))


if __name__ == "__main__":
    main()
