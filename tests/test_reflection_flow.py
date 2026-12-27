"""Isolated reflection across the real queue, claim and archive boundaries."""
import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from test_r2101_execution import OWNER, Stub, settings
from storage import CyreneStorage
from reflection_authority import ReflectionAuthority
from unittest.mock import patch
from thinker import build, reflection


def config(name="sample"):
    return {**settings(), "reflection": {"enabled": True, "batches": {
        name: {"project": "x", "scope_id": "selected", "refs": ["event:1"]}}}}


def fixture_db(path):
    """Only actual trusted ingress creates reflectable event associations."""
    store = CyreneStorage(str(path))
    with patch("storage.time.time", return_value=5):
        assert store.append_chat_turn(OWNER, "synthetic", "blue")[0] == 1
    with patch("storage.time.time", return_value=6):
        assert store.append_chat_turn(OWNER, "synthetic", "hidden-sibling-marker")[0] == 2
    with patch("storage.time.time", return_value=7):
        assert store.append_chat_turn("other", "synthetic", "hidden-owner-marker")[0] == 3
    authority = ReflectionAuthority(path)
    authority.initialize_mode(OWNER, "thinker_review")
    return authority


def durable_facts(path):
    # Metadata changes are intended in the Memory ledger. Every other table
    # (including raw flags and both original source records) must remain equal.
    with sqlite3.connect(path) as db:
        names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {name: db.execute("SELECT * FROM " + name).fetchall()
                for name in names if not name.startswith("reflection_")}


def app_for(path, config, models=None, **kwargs):
    return build(path, OWNER, config, models or {"stub": Model([])},
                 reflection_authority=ReflectionAuthority(path / "cyrene_memory.db"), **kwargs)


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
    before = durable_facts(path)

    async def run():
        model = Model([])
        model.outcome = outcome
        app = app_for(tmp_path, config(), {"stub": model})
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
    assert durable_facts(path) == before


@pytest.mark.parametrize("when", ["queued", "inflight", "revoked"])
def test_changed_inputs(tmp_path, when):
    path = tmp_path / "cyrene_memory.db"
    fixture_db(path)

    def change():
        with sqlite3.connect(path) as db:
            db.execute("UPDATE event_stream SET content='new' WHERE id=1")

    async def run():
        model = Model([])
        app = app_for(tmp_path, config(), {"stub": model})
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
    app = app_for(tmp_path, config(), {"stub": model})
    payload = reflection.prepare(app, "sample")[0]
    with ThreadPoolExecutor(2) as pool:
        jobs = list(pool.map(app.scheduler.store.submit_reflection, [payload, payload]))
    assert jobs[0]["job_id"] == jobs[1]["job_id"]
    asyncio.run(app.close())
    app = app_for(tmp_path, settings(), {"stub": model})
    assert app.scheduler.store.claim("tester") is None
    asyncio.run(app.close())
    # Reopening the same archive and submitting the same configured name
    # reads the same job, not a different Memory occupancy token.
    app = app_for(tmp_path, config(), {"stub": model})
    reopened_payload = reflection.prepare(app, "sample")[0]
    assert reopened_payload == payload
    reopened = app.scheduler.store.submit_reflection(reopened_payload)
    assert reopened["job_id"] == jobs[0]["job_id"]
    asyncio.run(app.close())
    app = app_for(tmp_path, config("renamed"), {"stub": model})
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
        app = app_for(tmp_path, {**config(), "fallback_model": "backup"},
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
        app = app_for(tmp_path, cfg, {"stub": Conflict([])})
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


def test_missing_authority_default_disabled(tmp_path):
    fixture_db(tmp_path / "cyrene_memory.db")
    async def run():
        model = Model([])
        app = build(tmp_path, OWNER, config(), {"stub": model})
        try:
            assert app is not None
            assert not (await app.request("GET", "status", {}, {}))["reflection_batches"]
            with pytest.raises(KeyError):
                await app.request("POST", "reflect", {}, {"batch_id": "sample"})
            assert not model.events
        finally:
            await app.close()
    asyncio.run(run())


def test_unlinked_event_even_numeric_collision_rejected(tmp_path):
    path = tmp_path / "cyrene_memory.db"
    store = CyreneStorage(str(path))
    store.append_raw_log(OWNER, "user", "blue")
    assert store.append_event("user", "blue", "synthetic", OWNER, created_at=5) == 1
    authority = ReflectionAuthority(path)
    authority.initialize_mode(OWNER, "thinker_review")
    async def run():
        model = Model([])
        app = app_for(tmp_path, config(), {"stub": model})
        try:
            with pytest.raises(ValueError):
                await app.request("POST", "reflect", {}, {"batch_id": "sample"})
            assert not model.events
        finally:
            await app.close()
    asyncio.run(run())


@pytest.mark.parametrize("archive_names", [("sample", "sample"), ("sample0", "sample1")])
def test_two_archives_same_memory_claim_only_once(tmp_path, archive_names):
    path = tmp_path / "cyrene_memory.db"
    authority = fixture_db(path)
    async def run():
        for i in range(2):
            (tmp_path / f"archive-{i}").mkdir()
        apps = [build(tmp_path / f"archive-{i}", OWNER, config(archive_names[i]), {"stub": Model([])},
                      reflection_authority=ReflectionAuthority(path)) for i in range(2)]
        try:
            results = await asyncio.gather(*(
                asyncio.to_thread(app.scheduler.store.submit_reflection,
                                  reflection.prepare(app, archive_names[i])[0])
                for i, app in enumerate(apps)), return_exceptions=True)
            assert sum(isinstance(result, dict) for result in results) == 1, results
            assert sum(isinstance(result, ValueError) for result in results) == 1, results
            winner = next(i for i,r in enumerate(results) if isinstance(r,dict))
            job = apps[winner].scheduler.store.claim("tester")
            await apps[winner].execute_job(job, apps[winner].scheduler.store, asyncio.Event())
            assert apps[winner].archive.read(job["run_id"])["status"] == "completed"
            assert sum(len(app.model.events) for app in apps) == 1
            with sqlite3.connect(path) as db:
                assert db.execute("SELECT state FROM reflection_source_items WHERE owner=? AND raw_id=1", (OWNER,)).fetchone()[0] != "consumed"
                assert db.execute("SELECT is_reflected FROM raw_logs WHERE id=1").fetchone()[0] == 0
        finally:
            for app in apps:
                await app.close()
    asyncio.run(run())


def test_mode_switch_during_provider_result_never_archives_candidate(tmp_path):
    path = tmp_path / "cyrene_memory.db"
    authority = fixture_db(path)
    before = durable_facts(path)
    async def run():
        model = Model([])
        _, epoch = authority.get_mode(OWNER)
        model.hook = lambda: authority.switch_mode(OWNER, "off", epoch)
        app = app_for(tmp_path, config(), {"stub": model})
        try:
            store = app.scheduler.store
            payload = reflection.prepare(app, "sample")[0]
            store.submit_reflection(payload)
            task = store.claim("tester")
            await app.execute_job(task, store, asyncio.Event())
            record = app.archive.read(task["run_id"])
            assert record["status"] == "failed" and "reflection" not in record
            assert len(model.events) == 1
            assert authority.lookup_receipt(OWNER, payload["request_id"]) is None
            assert (await app.request("GET", "status", {}, {}))["reflection_batches"] == []
        finally:
            await app.close()
    asyncio.run(run())
    assert durable_facts(path) == before


def test_queued_cancel_holds_memory_material(tmp_path):
    path = tmp_path / "cyrene_memory.db"
    authority = fixture_db(path)
    app = app_for(tmp_path, config(), {"stub": Model([])})
    try:
        store = app.scheduler.store
        payload = reflection.prepare(app, "sample")[0]
        job = store.submit_reflection(payload)
        assert store.cancel(job["job_id"])["status"] == "cancelled"
        assert store.claim("tester") is None
        with pytest.raises(ValueError):
            authority.get_claim(OWNER, payload["request_id"])
        with sqlite3.connect(path) as db:
            assert db.execute("SELECT state FROM reflection_source_items WHERE owner=? AND raw_id=1", (OWNER,)).fetchone()[0] == "hold"
            assert db.execute("SELECT is_reflected FROM raw_logs WHERE id=1").fetchone()[0] == 0
        assert not app.model.events
    finally:
        asyncio.run(app.close())
