"""Independent host boundary checks; all data is synthetic and network is prohibited."""
import asyncio
import copy
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import standalone  # noqa: E402

OWNER = "owner-A"
SCOPE = {
    "sources": ["event"],
    "since": 0, "until": 100,
    "projects": {"allowed": ["event:1", "event:2"], "sibling": ["event:3"]},
}
QUESTION = {"request_id": "independent-alpha", "question": "What changed?",
            "scope_id": "test", "filters": {"project": "allowed"}}


def settings(db=None):
    result = {"owner_user_id": OWNER, "subject_id": "different-core-subject",
              "memory": {"reflection": {"mode": "off"},
                         "embedding": {"enabled": False},
                         "memory_injection": {"enabled": False}}}
    if db is not None:
        result["demiurge_r24"] = {
            "enabled": True, "database": str(db), "allow_network": False,
            "thinker": {"enabled": True, "model": "offline", "scopes": {"test": SCOPE},
                        "retrieval": {"max_rounds": 0}},
            "model_port": {"enabled": True, "alias": "offline", "provider": "deepseek",
                           "model": "deepseek-flash", "key_env": "CYRENE_MODEL_DEEPSEEK_KEY",
                           "request_timeout_seconds": 20},
        }
    return copy.deepcopy(result)


class Offline:
    local = True
    model = "deepseek-flash"

    def __init__(self):
        self.calls = []

    async def complete(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        return {"content": json.dumps({"action": "final", "reason": "recorded",
                "conclusion": "confirmed", "unknown": "", "refs": ["event:1"]})}


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "selected.db"
    con = sqlite3.connect(path)
    con.executescript("""
        PRAGMA journal_mode=DELETE;
        CREATE TABLE event_stream(id INTEGER PRIMARY KEY,user_id TEXT,role TEXT,
                                  content TEXT,created_at REAL);
        INSERT INTO event_stream VALUES
             (1,'owner-A','user','OWN-WAL-BEFORE',1),
             (2,'owner-B','user','OTHER-OWNER-CANARY',2),
             (3,'owner-A','user','SIBLING-CANARY',3),
             (4,'different-core-subject','user','CORE-SUBJECT-CANARY',4);
    """)
    con.commit()
    try:
        yield path, con
    finally:
        con.close()


def host(path, cfg, model=None):
    return standalone.LocalChat(path, cfg, r24_test_models={"offline": model or Offline()})


def test_default_no_r24_import_or_archive(tmp_path):
    script = """
import asyncio, pathlib, sys
import standalone
host = standalone.LocalChat(pathlib.Path(sys.argv[1]), {})
assert host.thinker is None
assert not any(".demiurge_r24" in n or n == "demiurge_r24" or ".r24_host" in n
               or ".r24_model_bridge" in n for n in sys.modules)
assert not list(pathlib.Path(sys.argv[1]).rglob("thinker.db"))
asyncio.run(host.close())
"""
    subprocess.run([sys.executable, "-B", "-c", script, str(tmp_path)],
                   cwd=ROOT, check=True, capture_output=True, text=True)


def test_disabled_invalid_payload_does_not_import(tmp_path):
    script = """
import asyncio, pathlib, sys
import standalone
host = standalone.LocalChat(pathlib.Path(sys.argv[1]),
    {"demiurge_r24": {"enabled": False, "database": "/no/such/database",
                     "model_port": {"arbitrary": "ignored-disabled"}}})
assert host.thinker is None
assert not any(".demiurge_r24" in n or n == "demiurge_r24" for n in sys.modules)
assert not list(pathlib.Path(sys.argv[1]).rglob("thinker.db"))
asyncio.run(host.close())
"""
    subprocess.run([sys.executable, "-B", "-c", script, str(tmp_path)],
                   cwd=ROOT, check=True, capture_output=True, text=True)


def assert_refused(path, cfg):
    try:
        app = host(path, cfg)
    except ValueError:
        return
    try:
        assert app.thinker is None
    finally:
        asyncio.run(app.close())


@pytest.mark.parametrize("attack", ["both", "reflect", "missing", "relative", "unknown",
                                      "nonbool", "owner-type"])
def test_bad_configuration_does_not_enable_new_host(tmp_path, source, attack):
    db, _ = source
    cfg = settings(db)
    if attack == "both":
        cfg["thinker"] = {"enabled": True, "model": "offline", "scopes": {"test": SCOPE}}
    elif attack == "reflect":
        cfg["demiurge_r24"]["thinker"]["reflection"] = {"enabled": True}
    elif attack == "missing":
        cfg["demiurge_r24"]["database"] = str(tmp_path / "missing.db")
    elif attack == "relative":
        cfg["demiurge_r24"]["database"] = "selected.db"
    elif attack == "unknown":
        cfg["demiurge_r24"]["owner_user_id"] = "owner-B"
    elif attack == "nonbool":
        cfg["demiurge_r24"]["enabled"] = 1
    else:
        cfg["owner_user_id"] = 1
    data = tmp_path / "host"
    assert_refused(data, cfg)
    assert not (data / "demiurge_r24" / "thinker.db").exists()


@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_archive_does_not_alias_selected_memory(tmp_path, source, kind):
    db, con = source
    data = tmp_path / "host"
    archive = data / "demiurge_r24" / "thinker.db"
    archive.parent.mkdir(parents=True, mode=0o700)
    if kind == "symlink":
        archive.symlink_to(db)
    else:
        os.link(db, archive)
    before = db.read_bytes(), list(con.execute("SELECT * FROM event_stream"))
    assert_refused(data, settings(db))
    assert (db.read_bytes(), list(con.execute("SELECT * FROM event_stream"))) == before
    assert not con.execute("SELECT 1 FROM sqlite_master WHERE name='thinker_runs'").fetchone()


def test_archive_must_not_alias_ordinary_memory(tmp_path, source):
    db, _ = source
    data = tmp_path / "host"
    original = standalone.LocalChat(data, settings())
    asyncio.run(original.close())
    business = data / "cyrene_memory.db"
    alias = data / "demiurge_r24" / "thinker.db"
    alias.parent.mkdir(mode=0o700)
    os.link(business, alias)
    with sqlite3.connect(business) as con:
        before = con.execute("SELECT name,sql FROM sqlite_master ORDER BY name").fetchall()
    assert_refused(data, settings(db))
    with sqlite3.connect(business) as con:
        assert con.execute("SELECT name,sql FROM sqlite_master ORDER BY name").fetchall() == before


def test_snapshot_exact_owner_project_and_source_no_write(tmp_path, source):
    db, con = source
    # Freeze a consistent synthetic rollback-journal snapshot before construction.
    con.execute("UPDATE event_stream SET content='OWN-SNAPSHOT-COMMITTED' WHERE id=1")
    con.commit()
    model = Offline()
    before = hashlib.sha256(db.read_bytes()).digest()
    app = host(tmp_path / "host", settings(db), model)
    assert app.thinker is not None
    async def exercise():
        thinker = app.thinker
        try:
            for patch in ({"owner": "owner-B"}, {"database": str(tmp_path / "missing.db")},
                          {"filters": {"project": "ungranted"}}):
                with pytest.raises(ValueError):
                    thinker.prepare_job({**QUESTION, **patch})
            response = await thinker.request("POST", "submit", {}, QUESTION)
            await thinker.active
            result = thinker.archive.read(response["run_id"])
            assert result["status"] == "completed", result
            assert [r["ref"] for r in result["sources"]] == ["event:1"]
            assert "OWN-SNAPSHOT-COMMITTED" in str(result)
            assert len(model.calls) == 1
            assert "OWN-SNAPSHOT-COMMITTED" in str(model.calls)
            for forbidden in ("OTHER-OWNER-CANARY", "SIBLING-CANARY", "CORE-SUBJECT-CANARY"):
                assert forbidden not in str(model.calls) + str(result)
            assert thinker.reflection_authority is None
            assert thinker.reflection_batches == {}
        finally:
            await app.close()
    asyncio.run(exercise())
    assert before == hashlib.sha256(db.read_bytes()).digest()
    assert con.execute("SELECT content FROM event_stream WHERE id=1").fetchone()[0] == "OWN-SNAPSHOT-COMMITTED"


def test_restarted_lease_unknown_cannot_redispatch(tmp_path, source):
    db, _ = source
    cfg = settings(db)
    cfg["demiurge_r24"]["thinker"]["scheduler"] = {"enabled": True}
    model = Offline()
    data = tmp_path / "host"
    app = host(data, cfg, model)
    try:
        thinker = app.thinker
        payload = thinker.prepare_job(QUESTION)
        store = thinker.scheduler.store
        ticket = store.submit(QUESTION["request_id"], payload, payload["fingerprint"], payload["timeout"])
        now = store.clock()
        claim = store.claim("first", lease_seconds=1)
        assert claim["job_id"] == ticket["job_id"]
        assert store.may_dispatch(claim["job_id"], claim["token"])
    finally:
        asyncio.run(app.close())
    new = host(data, cfg, model)
    try:
        store = new.thinker.scheduler.store
        store.clock = lambda: now + 100
        assert store.reconcile() == 1
        assert store.get(claim["job_id"])["status"] == "review"
        assert store.claim("second") is None
        assert not store.may_dispatch(claim["job_id"], claim["token"])
        assert not store.bound_archive(claim["job_id"], claim["token"]).transition(claim["run_id"], "completed", conclusion="late")
        assert not model.calls
    finally:
        asyncio.run(new.close())


def test_queued_job_reauthorizes_changed_source(tmp_path, source):
    db, _ = source
    cfg = settings(db)
    cfg["demiurge_r24"]["thinker"]["scheduler"] = {"enabled": True}
    model = Offline()
    data = tmp_path / "host"
    app = host(data, cfg, model)
    try:
        thinker = app.thinker
        payload = thinker.prepare_job(QUESTION)
        thinker.scheduler.store.submit(QUESTION["request_id"], payload, payload["fingerprint"], payload["timeout"])
    finally:
        asyncio.run(app.close())
    replacement = tmp_path / "replacement.db"
    with sqlite3.connect(db) as original, sqlite3.connect(replacement) as copy_db:
        original.backup(copy_db)
    cfg["demiurge_r24"]["database"] = str(replacement)
    new = host(data, cfg, model)
    async def exercise():
        try:
            store = new.thinker.scheduler.store
            claim = store.claim("restarted")
            await new.thinker.execute_job(claim, store, asyncio.Event())
            assert not model.calls
            record = new.thinker.archive.read(claim["run_id"])
            assert record["status"] == "failed"
            assert record["error_code"] == "job_authority_changed"
        finally:
            await new.close()
    asyncio.run(exercise())


def test_cancelled_claim_cannot_dispatch(tmp_path, source):
    db, _ = source
    cfg = settings(db)
    cfg["demiurge_r24"]["thinker"]["scheduler"] = {"enabled": True}
    model = Offline()
    app = host(tmp_path / "host", cfg, model)
    async def exercise():
        try:
            thinker = app.thinker
            payload = thinker.prepare_job(QUESTION)
            store = thinker.scheduler.store
            ticket = store.submit(QUESTION["request_id"], payload, payload["fingerprint"], payload["timeout"])
            claim_time = store.clock()
            claim = store.claim("first")
            assert claim["job_id"] == ticket["job_id"]
            assert store.cancel(ticket["job_id"])["status"] == "cancelling"
            assert not store.may_dispatch(claim["job_id"], claim["token"])
            await thinker.execute_job(claim, store, asyncio.Event())
            assert not model.calls
            assert store.claim("other") is None
            # Scheduler normally owns finish; without it, lease expiry must recover
            # the cancelled claim and reject the stale worker.
            store.clock = lambda: claim_time + 100
            store.reconcile()
            assert store.get(ticket["job_id"])["status"] == "cancelled"
            assert store.claim("other") is None
        finally:
            await app.close()
    asyncio.run(exercise())


@pytest.mark.parametrize("checkpointed", [False, True])
def test_wal_source_rejected_without_mutating_snapshot(tmp_path, source, checkpointed):
    db, con = source
    assert con.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    con.execute("UPDATE event_stream SET content='OWN-WAL-NEW' WHERE id=1")
    con.commit()
    if checkpointed:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.close()
    before = {path.name: hashlib.sha256(path.read_bytes()).digest()
              for path in db.parent.glob(db.name + "*")}
    assert_refused(tmp_path / "host", settings(db))
    after = {path.name: hashlib.sha256(path.read_bytes()).digest()
             for path in db.parent.glob(db.name + "*")}
    assert before == after
    assert not (tmp_path / "host" / "demiurge_r24" / "thinker.db").exists()


def test_enabled_new_reader_does_not_seed_legacy_reflection(tmp_path, source):
    db, _ = source
    data = tmp_path / "host"
    cfg = settings()
    cfg["memory"]["reflection"] = {"mode": "legacy"}
    old = standalone.LocalChat(data, cfg)
    try:
        mode = old.plugin.reflection_authority.get_mode(OWNER)
        assert mode[0] == "legacy"
    finally:
        asyncio.run(old.close())
    assert_refused(data, settings(db))
    check = standalone.LocalChat(data, cfg)
    try:
        assert check.plugin.reflection_authority.get_mode(OWNER) == mode
        assert check.reflection_mode == "legacy"
    finally:
        asyncio.run(check.close())


def test_no_network_without_explicit_optin(tmp_path, source, monkeypatch):
    import socket

    db, _ = source
    monkeypatch.setenv("CYRENE_MODEL_DEEPSEEK_KEY", "fake-for-offline")
    calls = []
    def forbidden(*args, **kwargs):
        calls.append(args)
        raise AssertionError("unexpected network attempt")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    data = tmp_path / "host"
    with pytest.raises(ValueError):
        standalone.LocalChat(data, settings(db))
    assert not calls
    assert not (data / "demiurge_r24" / "thinker.db").exists()


def test_snapshot_mutation_during_host_lifetime_stops_new_dispatch(tmp_path, source):
    db, con = source
    model = Offline()
    app = host(tmp_path / "host", settings(db), model)
    con.execute("UPDATE event_stream SET content='mutated after trust binding' WHERE id=1")
    con.commit()
    async def exercise():
        try:
            thinker = app.thinker
            response = await thinker.request("POST", "submit", {}, QUESTION)
            await thinker.active
            result = thinker.archive.read(response["run_id"])
            assert result["status"] == "failed", result
            assert not model.calls
            assert "mutated after trust binding" not in str(result)
        finally:
            await app.close()
    asyncio.run(exercise())


def test_source_validation_does_not_drop_existing_process_lock(tmp_path, source):
    db, con = source
    script = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], timeout=0.1)
try:
    db.execute("BEGIN IMMEDIATE")
except sqlite3.OperationalError as exc:
    if "locked" not in str(exc).lower():
        raise
    sys.exit(10)
else:
    db.rollback()
    sys.exit(0)
"""
    def attempt():
        return subprocess.run([sys.executable, "-B", "-c", script, str(db)],
                              cwd=ROOT, check=False, capture_output=True).returncode
    con.execute("BEGIN IMMEDIATE")  # lock, but not yet dirty so no journal
    try:
        assert attempt() == 10
        app = host(tmp_path / "host", settings(db))
        try:
            assert app.thinker is not None
            assert attempt() == 10
        finally:
            asyncio.run(app.close())
        assert attempt() == 10
    finally:
        con.rollback()
    assert attempt() == 0


def test_mutation_during_delegated_query_discards_read_before_model(tmp_path, source, monkeypatch):
    import importlib

    db, _ = source
    module = importlib.import_module(standalone.__package__ + ".demiurge_r24.thinker.memory_access")
    original = module.query
    calls = []
    def mutate_after_query(*args, **kwargs):
        result = original(*args, **kwargs)
        with sqlite3.connect(db) as writer:
            writer.execute("UPDATE event_stream SET content='AFTER-READ-MUTATION' WHERE id=1")
            writer.commit()
        calls.append("after")
        return result
    monkeypatch.setattr(module, "query", mutate_after_query)
    model = Offline()
    app = host(tmp_path / "host", settings(db), model)
    async def exercise():
        try:
            thinker = app.thinker
            reply = await thinker.request("POST", "submit", {}, QUESTION)
            await thinker.active
            record = thinker.archive.read(reply["run_id"])
            assert calls == ["after"]
            assert record["status"] == "failed"
            assert not model.calls
            assert "OWN-WAL-BEFORE" not in str(record)
            assert "AFTER-READ-MUTATION" not in str(record)
        finally:
            await app.close()
    asyncio.run(exercise())


def test_queued_job_reauthorizes_removed_project_ref(tmp_path, source):
    db, _ = source
    cfg = settings(db)
    cfg["demiurge_r24"]["thinker"]["scheduler"] = {"enabled": True}
    model = Offline()
    data = tmp_path / "host"
    app = host(data, cfg, model)
    try:
        thinker = app.thinker
        payload = thinker.prepare_job(QUESTION)
        thinker.scheduler.store.submit(QUESTION["request_id"], payload, payload["fingerprint"], payload["timeout"])
    finally:
        asyncio.run(app.close())
    # Same exact source inode/bytes, but the trusted host removed a granted ref.
    cfg["demiurge_r24"]["thinker"]["scopes"]["test"]["projects"]["allowed"] = ["event:2"]
    new = host(data, cfg, model)
    async def exercise():
        try:
            store = new.thinker.scheduler.store
            claim = store.claim("restarted")
            await new.thinker.execute_job(claim, store, asyncio.Event())
            assert not model.calls
            record = new.thinker.archive.read(claim["run_id"])
            assert record["error_code"] == "job_authority_changed"
            assert record["status"] == "failed"
        finally:
            await new.close()
    asyncio.run(exercise())


def test_archive_must_not_alias_legacy_thinker(tmp_path, source):
    db, _ = source
    data = tmp_path / "host"
    cfg = settings()
    cfg["models"] = {"old": {"model": "fixture", "base_url": "http://127.0.0.1:1/v1"}}
    cfg["chat_model"] = "old"
    cfg["thinker"] = {"enabled": True, "model": "old", "scopes": {"test": SCOPE}}
    old = standalone.LocalChat(data, cfg)
    try:
        assert old.thinker is not None
    finally:
        asyncio.run(old.close())
    old_db = data / "thinker.db"
    new_db = data / "demiurge_r24" / "thinker.db"
    new_db.parent.mkdir(mode=0o700)
    os.link(old_db, new_db)
    before = hashlib.sha256(old_db.read_bytes()).digest()
    assert_refused(data, settings(db))
    assert before == hashlib.sha256(old_db.read_bytes()).digest()


def test_manual_duplicate_after_snapshot_change_no_new_dispatch(tmp_path, source):
    db, con = source
    cfg = settings(db)
    model = Offline()
    data = tmp_path / "host"
    app = host(data, cfg, model)
    async def exercise():
        try:
            thinker = app.thinker
            first = await thinker.request("POST", "submit", {}, QUESTION)
            await thinker.active
            previous = thinker.archive.read(first["run_id"])
            assert previous["status"] == "completed"
            assert len(model.calls) == 1
            con.execute("UPDATE event_stream SET content='CHANGED-AFTER-DELIVERY' WHERE id=1")
            con.commit()
            repeat = await thinker.request("POST", "submit", {}, QUESTION)
            assert repeat["run_id"] == first["run_id"]
            assert thinker.archive.read(first["run_id"]) == previous
            fresh = await thinker.request("POST", "submit", {}, {**QUESTION, "request_id": "new-request"})
            await thinker.active
            assert thinker.archive.read(fresh["run_id"])["status"] == "failed"
            assert len(model.calls) == 1
            return first["run_id"], previous
        finally:
            await app.close()
    key, previous = asyncio.run(exercise())
    changed = copy.deepcopy(cfg)
    changed["demiurge_r24"]["thinker"]["scopes"]["test"]["projects"]["allowed"] = ["event:2"]
    restarted = host(data, changed, model)
    async def check():
        try:
            with pytest.raises(ValueError):
                await restarted.thinker.request("POST", "submit", {}, QUESTION)
            # Historical already-delivered evidence is an archive record, not
            # a fresh retrieval. It remains readable to its original owner.
            assert await restarted.thinker.request("GET", "result", {"run_id": key}, {}) == previous
            assert len(model.calls) == 1
        finally:
            await restarted.close()
    asyncio.run(check())


def test_disable_scheduler_preserves_queued_job_without_replay(tmp_path, source):
    db, _ = source
    cfg = settings(db)
    cfg["demiurge_r24"]["thinker"]["scheduler"] = {"enabled": True}
    model = Offline()
    data = tmp_path / "host"
    app = host(data, cfg, model)
    try:
        thinker = app.thinker
        payload = thinker.prepare_job(QUESTION)
        ticket = thinker.scheduler.store.submit(QUESTION["request_id"], payload, payload["fingerprint"], payload["timeout"])
    finally:
        asyncio.run(app.close())
    cfg["demiurge_r24"]["thinker"]["scheduler"] = {"enabled": False}
    manual = host(data, cfg, model)
    async def exercise():
        try:
            assert manual.thinker.scheduler is None
            manual.start()
            with pytest.raises(ValueError):
                await manual.thinker.request("POST", "submit", {}, QUESTION)
            assert not model.calls
        finally:
            await manual.close()
    asyncio.run(exercise())
    with sqlite3.connect(data / "demiurge_r24" / "thinker.db") as archive:
        assert archive.execute("SELECT status,attempt_no FROM thinker_jobs WHERE job_id=?",
                               (ticket["job_id"],)).fetchone() == ("queued", 0)
