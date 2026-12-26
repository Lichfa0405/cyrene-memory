"""Synthetic tests only. No model endpoint and no existing data directory."""

import asyncio
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from thinker import build, evidence
from thinker.archive import Archive

SCOPE = {"event_ids": [1, 2, 3], "task_ids": [1], "since": 100, "until": 200}
CONFIG = {"enabled": True, "model": "mock", "scopes": {"demo": SCOPE}}
QUESTION = {"request_id": "first", "question": "后来怎样了？", "scope_id": "demo"}
ANSWER = {"reason": "有原话", "conclusion": "改为按需加载", "unknown": "是否上线",
          "refs": ["event:1", "task:1"]}


class Model:
    model = "fixture"

    def __init__(self):
        self.complete = AsyncMock(return_value={"content": json.dumps(ANSWER)})


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "cyrene_memory.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
        CREATE TABLE event_stream(id INTEGER, user_id TEXT, created_at REAL, role TEXT, content TEXT);
        CREATE TABLE tasks(id INTEGER, user_id TEXT, updated_at REAL, title TEXT, status TEXT, summary TEXT);
        INSERT INTO event_stream VALUES (1,'a',150,'user','按需加载'),
                                        (2,'b',150,'user','wrong owner'),
                                        (3,'a',201,'user','wrong time');
        INSERT INTO tasks VALUES (1,'a',160,'验证','active','等待上线');
        """)
    return path


def service(db, model, **opts):
    app = build(db.parent, "a", {**CONFIG, **opts}, {"mock": model})
    assert app
    return app


def send(app, **kw):
    return app.request("POST", "submit", {}, {**QUESTION, **kw})


def test_default_off_invalid_and_alias(db):
    model = Model()
    for opts in ({}, {"enabled": "true"}, {**CONFIG, "timeout_seconds": -1},
                 {**CONFIG, "scopes": {"demo": {**SCOPE, "sql": "no"}}}):
        assert build(db.parent, "a", opts, {"mock": model}) is None
    dest = db.parent / "thinker.db"
    assert not dest.exists()
    before = db.read_bytes()
    for link in (os.link, os.symlink):
        link(db, dest)
        assert build(db.parent, "a", CONFIG, {"mock": model}) is None
        assert db.read_bytes() == before
        dest.unlink()
    model.complete.assert_not_called()


def test_read_only_and_scope(db, monkeypatch):
    connect = sqlite3.connect
    connections = []

    def checked(*args, **kwargs):
        assert kwargs["uri"] is True and args[0].endswith("?mode=ro")
        conn = connect(*args, **kwargs)
        # Probe on a separate read-only connection: a failed DELETE can leave
        # the implicitly-started transaction open under Python 3.12 sqlite3,
        # which would make snapshot's explicit BEGIN fail for the wrong reason.
        with closing(connect(*args, **kwargs)) as probe:
            with pytest.raises(sqlite3.OperationalError):
                probe.execute("DELETE FROM tasks")
        connections.append(conn)
        return conn

    monkeypatch.setattr(evidence.sqlite3, "connect", checked)
    rows = evidence.snapshot(db, "a", SCOPE)
    assert [r["ref"] for r in rows] == ["event:1", "task:1"]
    assert "wrong" not in str(rows)
    with pytest.raises(sqlite3.ProgrammingError):
        connections[0].execute("SELECT 1")


def test_completion_idempotence_restart_and_owner(db):
    async def check():
        model = Model()
        before = sha256(db.read_bytes()).digest()
        app = service(db, model)
        with pytest.raises(ValueError):
            await send(app, scope_id="forbidden")
        with pytest.raises(ValueError):
            await send(app, path="ignored")
        ticket = await send(app)
        key = ticket["run_id"]
        await app.active
        assert (await send(app))["run_id"] == key
        with pytest.raises(ValueError):
            await send(app, question="changed")
        assert app.archive.read(key)["status"] == "completed"
        assert app.archive.read(key)["usage"] is None
        assert model.complete.await_count == 1
        await app.close()
        resumed = service(db, model)
        assert resumed.archive.read(key)["sources"][0]["ref"] == "event:1"
        assert len(resumed.archive.read()["runs"]) == 1
        with pytest.raises(KeyError):
            Archive(db.parent, "b").read(key)
        assert sha256(db.read_bytes()).digest() == before
        await resumed.close()
    asyncio.run(check())


@pytest.mark.parametrize("response", [
    {"tool_calls": [{"name": "write"}], "content": json.dumps(ANSWER)},
    {"content": json.dumps({**ANSWER, "refs": ["event:2"]})},
    {"content": "not JSON"},
    RuntimeError("private model exception"),
])
def test_reject_invalid_results(db, response):
    async def check():
        model = Model()
        if isinstance(response, Exception):
            model.complete.side_effect = response
        else:
            model.complete.return_value = response
        app = service(db, model)
        key = (await send(app))["run_id"]
        await app.active
        result = app.archive.read(key)
        assert result["status"] == "failed" and not result["sources"]
        assert "private model exception" not in str(result)
        await app.close()
    asyncio.run(check())


def test_missing_evidence_and_restart(db):
    async def check():
        model = Model()
        scope = {**SCOPE, "event_ids": [], "task_ids": []}
        app = service(db, model, scopes={"demo": scope})
        key = (await send(app))["run_id"]
        await app.active
        assert app.archive.read(key)["status"] == "insufficient"
        model.complete.assert_not_called()
        pending, _ = app.archive.reserve("orphan", "demo", "test", "mock", False)
        await app.close()
        resumed = service(db, model)
        assert resumed.archive.read(pending["run_id"])["status"] == "interrupted"
        assert not resumed.busy
        await resumed.close()
    asyncio.run(check())


def test_timeout_does_not_free_slot_or_overwrite_result(db):
    async def check():
        model = Model()
        release = asyncio.Event()

        async def blocked(*args, **kw):
            await release.wait()
            return {"content": json.dumps(ANSWER)}

        model.complete.side_effect = blocked
        app = service(db, model, timeout_seconds=0.03)
        key = (await send(app))["run_id"]
        async with asyncio.timeout(5):
            while app.archive.read(key)["status"] != "timed_out":
                await asyncio.sleep(0.01)
        assert app.busy
        with pytest.raises(ValueError):
            await send(app, request_id="other")
        release.set()
        await app.active
        assert app.archive.read(key)["status"] == "timed_out"
        assert not app.busy
        await app.close()
    asyncio.run(check())
