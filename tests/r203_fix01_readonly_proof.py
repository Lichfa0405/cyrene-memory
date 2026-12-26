"""F11: Linux/bubblewrap isolation receipt, synthetic fixture and model stub only.

Run: python tests/r203_fix01_readonly_proof.py
No input path option: this script must never open a real memory database.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, unquote, urlsplit


def require(condition, message):
    # These checks must stay active under python -O.
    if not condition:
        raise RuntimeError(message)


def ro_uri(path):
    return path.resolve(strict=True).as_uri() + "?mode=ro"


def hashes(path):
    """Physical hash and logical hash of the standalone, closed snapshot."""
    with closing(sqlite3.connect(ro_uri(path), uri=True)) as db:
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "integrity check")
        logical = "\n".join(db.iterdump()).encode()
    return {"physical_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "logical_sha256": hashlib.sha256(logical).hexdigest()}


class Stub:
    model = "synthetic-only"

    async def complete(self, messages, tools=None, **kwargs):
        require(not tools, "unexpected model tool dispatch")
        evidence = json.loads(messages[-1]["content"])["evidence"]
        refs = {row["ref"] for row in evidence}
        require("event:1" in refs, "snapshot record missing")
        require("snapshot-version-one" in json.dumps(evidence), "incorrect snapshot revision")
        require("source-version-two" not in json.dumps(evidence), "live source leaked")
        return {"content": json.dumps({
            "action": "final", "reason": "Recorded synthetic snapshot revision",
            "conclusion": "Snapshot version one", "unknown": "Later live state not established",
            "refs": ["event:1"],
        })}


def worker(source_path, decoy_path):
    """Only called inside the minimal mount namespace; no direct-worker fallback."""
    require(Path("/app/thinker/__init__.py").is_file(), "isolated worker mount absent")
    require(not Path("/proc").exists(), "unexpected process filesystem")
    source = Path(source_path)
    second = Path(decoy_path)
    require(source.is_absolute() and second.is_absolute()
            and source.name == "live.db" and second.name == "other.db"
            and source.parent == second.parent and source.parent.name == "source"
            and source.parent.parent.name.startswith("r203-fix01-readonly-"),
            "invalid fixture paths")
    sys.path.insert(0, "/app")
    from thinker import build

    root = Path("/data")
    memory = root / "cyrene_memory.db"
    archive = root / "thinker.db"
    opens, writes, probes = [], [], []
    phase = "thinker"
    original_connect = sqlite3.connect
    write_names = (
        "SQLITE_INSERT", "SQLITE_UPDATE", "SQLITE_DELETE",
        "SQLITE_CREATE_INDEX", "SQLITE_CREATE_TABLE", "SQLITE_CREATE_TEMP_INDEX",
        "SQLITE_CREATE_TEMP_TABLE", "SQLITE_CREATE_TEMP_TRIGGER", "SQLITE_CREATE_TEMP_VIEW",
        "SQLITE_CREATE_TRIGGER", "SQLITE_CREATE_VIEW", "SQLITE_DROP_INDEX",
        "SQLITE_DROP_TABLE", "SQLITE_DROP_TEMP_INDEX", "SQLITE_DROP_TEMP_TABLE",
        "SQLITE_DROP_TEMP_TRIGGER", "SQLITE_DROP_TEMP_VIEW", "SQLITE_DROP_TRIGGER",
        "SQLITE_DROP_VIEW", "SQLITE_ALTER_TABLE", "SQLITE_REINDEX", "SQLITE_ANALYZE",
        "SQLITE_CREATE_VTABLE", "SQLITE_DROP_VTABLE", "SQLITE_ATTACH", "SQLITE_DETACH",
    )
    write_ops = {getattr(sqlite3, name): name for name in write_names}

    def monitored_connect(database, *args, **kwargs):
        raw = os.fsdecode(database)
        parsed = urlsplit(raw)
        target = unquote(parsed.path) if parsed.scheme == "file" else raw
        mode = parse_qs(parsed.query).get("mode", [None])[0]
        row = {"target": target, "mode": mode, "uri": kwargs.get("uri", False),
               "phase": phase, "opened": False, "query_only_enabled": False}
        opens.append(row)
        conn = original_connect(database, *args, **kwargs)
        row["opened"] = True
        # Observe but do not deny: sqlite3 / the kernel must reject the writes.
        def authorizer(action, first, second, database_name, trigger):
            if action == sqlite3.SQLITE_PRAGMA and first.lower() == "query_only" and second is not None and second.lower() in ("on", "1"):
                row["query_only_enabled"] = True
            if action in write_ops:
                writes.append({"target": target, "operation": write_ops[action],
                               "phase": phase, "database": database_name})
            return sqlite3.SQLITE_OK
        conn.set_authorizer(authorizer)
        return conn

    def network_guard(event, args):
        # Local asyncio wakeup socketpairs are allowed; outbound connections and
        # subprocesses are not. The fixture substitutes the model in-process.
        if event in ("socket.connect", "socket.getaddrinfo", "subprocess.Popen"):
            raise PermissionError("network or subprocess forbidden in the fixture")

    sys.addaudithook(network_guard)
    sqlite3.connect = monitored_connect

    async def think():
        scope = {"sources": ["event"], "since": 1, "until": 100,
                 "projects": {"test": ["event:1"]}}
        app = build(root, "proof-owner", {"enabled": True, "model": "stub",
                    "scopes": {"proof": scope}, "retrieval": {"max_rounds": 0}},
                    {"stub": Stub()})
        require(app is not None, "thinker disabled unexpectedly")
        try:
            ticket = await app.request("POST", "submit", {}, {
                "request_id": "readonly-proof", "scope_id": "proof", "question": "Snapshot revision?",
                "filters": {"project": "test"},
            })
            await asyncio.wait_for(app.active, timeout=10)
            result = app.archive.read(ticket["run_id"])
            require(result["status"] == "completed", "thinking did not complete")
            require(result["conclusion"] == "Snapshot version one", "incorrect conclusion")
            return result["status"]
        finally:
            await app.close()

    try:
        status = asyncio.run(think())
        actual_memory = [row for row in opens if row["target"] == str(memory)]
        require(actual_memory and all(row["mode"] == "ro" and row["uri"] and row["opened"]
                                      and row["query_only_enabled"] for row in actual_memory), "not all actual memory opens were read-only")
        require(not any(row["target"] == str(memory) for row in writes), "thinker tried a memory write")
        require(any(row["target"] == str(archive) and row["operation"] == "SQLITE_INSERT"
                    for row in writes), "independent archive write not observed")
        require(all(row["target"] in (str(memory), str(archive)) for row in opens),
                "actual run attempted another database")

        phase = "explicit-negative-probes"
        # Disable query_only deliberately, to prove that sqlite URI mode=ro
        # itself rejects the write rather than just a cooperative SQL setting.
        with closing(sqlite3.connect(ro_uri(memory), uri=True)) as conn:
            conn.execute("PRAGMA query_only=OFF")
            require(conn.execute("PRAGMA query_only").fetchone() == (0,), "query_only still on")
            try:
                conn.execute("UPDATE event_stream SET content='forbidden-probe' WHERE id=1")
            except sqlite3.OperationalError as exc:
                require(exc.sqlite_errorcode & 0xff == sqlite3.SQLITE_READONLY, "wrong SQL failure")
                probes.append({"probe": "sqlite-mode-ro-update-query-only-off", "error": exc.sqlite_errorname})
            else:
                raise RuntimeError("SQLite accepted a write")
        require(any(row["target"] == str(memory) and row["operation"] == "SQLITE_UPDATE"
                    and row["phase"] == phase for row in writes), "attempt was not observed")

        # Independently show that write access is denied by the filesystem,
        # even if an accidental code path requests a writable file.
        try:
            fd = os.open(memory, os.O_WRONLY)
        except OSError as exc:
            import errno
            require(exc.errno == errno.EROFS, "unexpected mount write failure")
            probes.append({"probe": "os-open-write", "errno": "EROFS"})
        else:
            os.close(fd)
            raise RuntimeError("memory mount is writable")

        # The synthetic live DB and a second existing database are outside
        # the namespace. Test both via the SQLite driver, not just Python stat.
        for label, path in (("live-source", source_path), ("other-db", decoy_path)):
            require(not Path(path).exists(), "extra memory was mounted")
            try:
                with closing(sqlite3.connect(Path(path).as_uri()+"?mode=ro", uri=True)):
                    raise RuntimeError("opened forbidden database")
            except sqlite3.OperationalError as exc:
                require(exc.sqlite_errorcode & 0xff == sqlite3.SQLITE_CANTOPEN, "wrong isolation failure")
                probes.append({"probe": label, "error": exc.sqlite_errorname})
        # Do not expose arbitrary external path names in a receipt. Both
        # paths came from our synthetic parent; label them consistently.
        for row in opens:
            row["target"] = {source_path: "<synthetic live source>",
                             decoy_path: "<synthetic other db>"}.get(row["target"], row["target"])
        print(json.dumps({"status": status, "database_opens": opens,
                          "sql_write_attempts": writes, "negative_probes": probes}, sort_keys=True))
    finally:
        sqlite3.connect = original_connect


def prove(base: Path):
    require(sys.platform == "linux", "This proof requires Linux mount namespaces")
    bwrap = shutil.which("bwrap")
    require(bwrap, "Install bubblewrap; no unsandboxed proof fallback")
    source_dir = base / "source"
    source_dir.mkdir()
    source = source_dir / "live.db"
    snapshot = base / "snapshot.db"
    second = source_dir / "other.db"
    archive_dir = base / "archive"
    archive_dir.mkdir()
    with closing(sqlite3.connect(second)) as db:
        db.execute("CREATE TABLE unavailable(x)")
        db.commit()
    # Keep the synthetic source writer open across snapshot creation and
    # thinker execution. Never pause a service for the sake of a file hash.
    with closing(sqlite3.connect(source)) as live:
        require(live.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal", "no WAL")
        live.executescript("""
            CREATE TABLE event_stream(id INTEGER PRIMARY KEY,user_id TEXT,created_at REAL,role TEXT,content TEXT);
            INSERT INTO event_stream VALUES (1,'proof-owner',50,'user','snapshot-version-one');
        """)
        live.commit()
        require(Path(str(source)+"-wal").stat().st_size > 0, "no live WAL")
        with closing(sqlite3.connect(ro_uri(source), uri=True)) as reader, closing(sqlite3.connect(snapshot)) as dest:
            reader.execute("PRAGMA query_only=ON")
            reader.backup(dest)
            # The backup is a closed standalone rollback-journal DB. No WAL/
            # SHM sidecars are needed or granted to the child.
            require(dest.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete", "snapshot sidecar mode")
        before = hashes(snapshot)
        live.execute("UPDATE event_stream SET content='source-version-two' WHERE id=1")
        live.commit()
        require(live.execute("SELECT content FROM event_stream").fetchone() == ("source-version-two",),
                "synthetic source did not advance")
        with closing(sqlite3.connect(ro_uri(snapshot), uri=True)) as db:
            require(db.execute("SELECT content FROM event_stream").fetchone() == ("snapshot-version-one",),
                    "snapshot is not independent")
        # Mount a minimal root, not the host root. No /proc, no /home, no
        # production config or source DB mounts; one read-only memory file,
        # independent writable archive directory, trusted interpreter/libs/code.
        script = Path(__file__).resolve()
        python_root = Path(sys.base_prefix).resolve()
        python = Path(sys._base_executable).resolve()
        require(python.is_relative_to(python_root), "interpreter outside runtime prefix")
        cmd = [bwrap, "--unshare-pid", "--unshare-ipc", "--die-with-parent",
               "--new-session", "--clearenv", "--dev", "/dev", "--tmpfs", "/tmp"]
        for lib in ("/lib", "/lib64", "/usr/lib", "/usr/lib64"):
            if Path(lib).is_dir():
                cmd += ["--ro-bind", lib, lib]
        cmd += ["--ro-bind", str(python_root), str(python_root),
                "--ro-bind", str(script.parent.parent / "thinker"), "/app/thinker",
                "--ro-bind", str(script), "/app/proof.py",
                "--bind", str(archive_dir), "/data",
                "--ro-bind", str(snapshot), "/data/cyrene_memory.db",
                "--chdir", "/app", "--", str(python), "-I", "-B", "/app/proof.py",
                "--worker", str(source), str(second)]
        # No inherited environment or open input descriptors.
        child = subprocess.run(cmd, capture_output=True, text=True, timeout=30,
                               env={"PATH": os.defpath}, stdin=subprocess.DEVNULL, check=False)
        require(child.returncode == 0, f"isolated worker failed: {child.stderr}")
        receipt = json.loads(child.stdout)
        after = hashes(snapshot)
        require(before == after, "snapshot changed")
        require(not any(Path(str(snapshot)+suffix).exists() for suffix in ("-wal", "-shm", "-journal")),
                "snapshot sidecar appeared")
        with closing(sqlite3.connect(ro_uri(archive_dir / "thinker.db"), uri=True)) as db:
            archive_count = db.execute("SELECT count(*) FROM thinker_runs WHERE status='completed'").fetchone()[0]
        require(archive_count == 1, "archive completion was not persisted")
        receipt.update({
            "fixture": "synthetic WAL source and independent SQLite backup",
            "isolation": "bubblewrap minimal read-only mounts; no host root or process filesystem; archive separate",
            "live_source_advanced_after_snapshot": True,
            "snapshot_before": before, "snapshot_after": after,
            "snapshot_unchanged": True, "archive_completed_rows": archive_count,
            "paid_api_calls": 0,
            "boundary": "Network namespace not required for this offline stub; Python audit denies connect/process. "
                        "Demonstrates fixture isolation only, not a production process audit.",
        })
        return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        worker(*args.worker)
    else:
        with TemporaryDirectory(prefix="r203-fix01-readonly-") as folder:
            print(json.dumps(prove(Path(folder)), ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
