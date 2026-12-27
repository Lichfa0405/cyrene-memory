"""Isolated reflection across the real queue, claim and archive boundaries."""
import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from test_r2101_execution import OWNER, Stub, fixture_db, settings
from thinker import build, reflection


def config(name="sample"):
    return {**settings(), "reflection": {"enabled": True, "batches": {
        name: {"project": "x", "scope_id": "selected", "refs": ["event:1"]}}}}


class Model(Stub):
    outcome = "proposed"
    hook = None

    async def complete(self, messages, tools=None, **kwargs):
        assert tools is None
        self.events.append(messages)
        if self.hook:
            self.hook()
        if self.outcome == "invalid":
            return {"content": "not-json"}
        claim = {"kind": "decision", "statement": "choose blue", "counter": [],
                 "support": [{"ref": "event:1", "quote": "blue"}]}
        return {"reasoning_content": "do-not-persist", "content": json.dumps({"outcome": self.outcome, "reason": "synthetic",
                                      "claims": [claim] if self.outcome == "proposed" else []})}


@pytest.mark.parametrize("outcome,status", [("proposed", "completed"), ("unknown", "insufficient"),
                                            ("no_change", "completed"), ("invalid", "failed")])
def test_job(tmp_path, outcome, status):
    path = tmp_path / "cyrene_memory.db"
    fixture_db(path)
    before = path.read_bytes()

    async def run():
        model = Model([])
        model.outcome = outcome
        app = build(tmp_path, OWNER, config(), {"stub": model})
        try:
            assert (await app.request("GET", "status", {}, {}))["reflection_batches"] == [
                {"batch_id": "sample", "count": 1, "project": "x"}]
            a, b = await asyncio.gather(*(app.request("POST", "reflect", {}, {"batch_id": "sample"})
                                          for _ in range(2)))
            assert a["job_id"] == b["job_id"]
            async with asyncio.timeout(5):
                while True:
                    job = app.scheduler.store.get(a["job_id"])
                    if job["status"] not in ("queued", "running"):
                        break
                    await asyncio.sleep(.02)
            record = app.archive.read(job["run_id"])
            assert job["status"] == record["status"] == status, record
            assert job["source"] == "reflection" and job["job_type"] == "reflect"
            assert len(model.events) == 1 and "hidden-" not in str(model.events)
            assert "blue" in str(model.events)
            if status == "failed":
                assert "reflection" not in record
            else:
                assert record["reflection"]["outcome"] == outcome
                assert "do-not-persist" not in str(record)
                assert record["evidence"][0]["quote"] == "blue"
                if outcome == "proposed":
                    assert record["reflection"]["review_status"] == "pending"
                    assert record["sources"][0]["ref"] == "event:1"
        finally:
            await app.close()
    asyncio.run(run())
    assert path.read_bytes() == before


@pytest.mark.parametrize("when", ["queued", "inflight", "revoked"])
def test_changed_inputs(tmp_path, when):
    path = tmp_path / "cyrene_memory.db"
    fixture_db(path)

    def change():
        with sqlite3.connect(path) as db:
            db.execute("UPDATE event_stream SET content='new' WHERE id=1")

    async def run():
        model = Model([])
        app = build(tmp_path, OWNER, config(), {"stub": model})
        store = app.scheduler.store
        try:
            store.submit_reflection(reflection.prepare(app, "sample")[0])
            if when == "queued":
                change()
            elif when == "inflight":
                app.model.hook = change
            else:
                app.reflection_batches.clear()
            task = store.claim("tester")
            await app.execute_job(task, store, asyncio.Event())
            record = app.archive.read(task["run_id"])
            assert record["status"] == "failed" and "reflection" not in record
            assert len(model.events) == int(when == "inflight")
        finally:
            await app.close()
    asyncio.run(run())


def test_durable_reservation(tmp_path):
    fixture_db(tmp_path / "cyrene_memory.db")
    model = Model([])
    app = build(tmp_path, OWNER, config(), {"stub": model})
    payload = reflection.prepare(app, "sample")[0]
    with ThreadPoolExecutor(2) as pool:
        jobs = list(pool.map(app.scheduler.store.submit_reflection, [payload, payload]))
    assert jobs[0]["job_id"] == jobs[1]["job_id"]
    asyncio.run(app.close())
    app = build(tmp_path, OWNER, settings(), {"stub": model})
    assert app.scheduler.store.claim("tester") is None
    asyncio.run(app.close())
    app = build(tmp_path, OWNER, config("renamed"), {"stub": model})
    with pytest.raises(ValueError, match="其他反思批次"):
        app.scheduler.store.submit_reflection(reflection.prepare(app, "renamed")[0])
    asyncio.run(app.close())
    assert not model.events


def test_no_implicit_backup_or_retry(tmp_path):
    fixture_db(tmp_path / "cyrene_memory.db")

    class Unavailable(Exception):
        info = {"http_status": 503}

    async def run():
        primary, backup = Model([]), Model([])
        app = build(tmp_path, OWNER, {**config(), "fallback_model": "backup"},
                    {"stub": primary, "backup": backup})
        def fail():
            raise Unavailable()
        app.model.hook = fail
        store = app.scheduler.store
        try:
            store.submit_reflection(reflection.prepare(app, "sample")[0])
            task = store.claim("tester")
            await app.execute_job(task, store, asyncio.Event())
            assert app.archive.read(task["run_id"])["status"] == "failed"
            assert len(primary.events) == 1 and not backup.events
        finally:
            await app.close()
    asyncio.run(run())


def test_counter_keeps_full_timeline_and_blocks_acceptance(tmp_path):
    fixture_db(tmp_path / "cyrene_memory.db")
    cfg = config()
    cfg["scopes"]["selected"]["projects"]["x"].append("event:2")
    cfg["reflection"]["batches"]["sample"]["refs"].insert(0, "event:2")

    class Conflict(Stub):
        async def complete(self, messages, **kwargs):
            assert [e["ref"] for e in json.loads(messages[-1]["content"])["evidence"]] == ["event:1", "event:2"]
            claim = {"kind": "decision", "statement": "blue",
                     "counter": [{"ref": "event:2", "quote": "sibling"}],
                     "support": [{"ref": "event:1", "quote": "blue"}]}
            return {"content": json.dumps(dict(outcome="proposed", claims=[claim], reason="contrast"))}

    async def run():
        app = build(tmp_path, OWNER, cfg, {"stub": Conflict([])})
        store = app.scheduler.store
        try:
            store.submit_reflection(reflection.prepare(app, "sample")[0])
            task = store.claim("tester")
            await app.execute_job(task, store, asyncio.Event())
            record = app.archive.read(task["run_id"])
            assert record["reflection"]["review_status"] == "hold"
            assert [item["ref"] for item in record["evidence"]] == ["event:1", "event:2"]
            assert len(record["reflection"]["proposal_hash"]) == 64
        finally:
            await app.close()
    asyncio.run(run())
