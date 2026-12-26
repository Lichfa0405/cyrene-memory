"""Actual R2.1 execution path, synthetic SQLite and model stubs only."""
from __future__ import annotations
import asyncio
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from thinker import build, inference

OWNER = "job-owner"
SCOPE = {"sources": ["event"], "since": 1, "until": 100,
         "projects": {"x": ["event:1"]}, "links": {}}
BODY = {"request_id": "job-1", "question": "synthetic decision?", "scope_id": "selected"}
FINAL = {"action": "final", "reason": "The source records the choice",
         "conclusion": "blue", "unknown": "not deployed", "refs": ["event:1"]}


class Stub:
    model = "stub"
    endpoint = "http://127.0.0.1:1/v1/chat/completions"
    def __init__(self, events):
        self.events = events
    async def complete(self, messages, tools=None, **kw):
        assert tools is None
        self.events.append(messages)
        return {"content": "OK" if len(messages) == 1 else json.dumps(FINAL)}


def fixture_db(path):
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE event_stream(id INTEGER PRIMARY KEY,user_id TEXT,created_at REAL,role TEXT,content TEXT);
        INSERT INTO event_stream VALUES(1,'job-owner',5,'user','blue');
        INSERT INTO event_stream VALUES(2,'job-owner',6,'user','hidden-sibling-marker');
        INSERT INTO event_stream VALUES(3,'other',7,'user','hidden-owner-marker');
        """)
        db.commit()


def settings(enabled=True):
    return {"enabled": True, "model": "stub", "scopes": {"selected": deepcopy(SCOPE)},
            "retrieval": {"max_rounds": 0}, "scheduler": {"enabled": enabled}}


def claim(app, payload):
    store = app.scheduler.store
    record = store.submit(payload["request_id"], payload, payload["fingerprint"], payload["timeout"])
    claimed = store.claim("test-worker", concurrency=1, lease_seconds=30)
    assert claimed["job_id"] == record["job_id"]
    return claimed, store


def test_execution_marker_before_call_and_read_only(tmp_path):
    fixture_db(tmp_path / "cyrene_memory.db")
    before = sha256((tmp_path / "cyrene_memory.db").read_bytes()).digest()
    async def exercise():
        messages = []
        app = build(tmp_path, OWNER, settings(), {"stub": Stub(messages)})
        assert app is not None
        task, store = claim(app, app.prepare_job(BODY))
        order = []
        real = store.may_dispatch
        def marker(job, token):
            result = real(job, token)
            order.append(result)
            assert not messages
            return result
        store.may_dispatch = marker
        await app.execute_job(task, store, asyncio.Event())
        assert order == [True] and len(messages) == 1
        assert "hidden-sibling-marker" not in str(messages)
        assert "hidden-owner-marker" not in str(messages)
        assert app.archive.read(task["run_id"])["status"] == "completed"
        assert app.job_id is None and app.active_attempts == []
        await app.close()
    asyncio.run(exercise())
    assert sha256((tmp_path / "cyrene_memory.db").read_bytes()).digest() == before


@pytest.mark.parametrize("change", ["grant", "model", "budget", "timeout", "tamper"])
def test_execution_config_change_fails_closed(tmp_path, change):
    fixture_db(tmp_path / "cyrene_memory.db")
    async def exercise():
        messages = []
        app = build(tmp_path, OWNER, settings(), {"stub": Stub(messages)})
        task, store = claim(app, app.prepare_job(BODY))
        if change == "grant":
            app.scopes["selected"]["projects"]["x"].append("event:2")
        elif change == "model":
            app.clients[0][1].endpoint = "http://127.0.0.1:2/v1/chat/completions"
        elif change == "budget":
            app.budget["max_rounds"] = 1
        elif change == "timeout":
            app.timeout += 1
        else:
            task["payload"]["question"] = "tampered question"
        await app.execute_job(task, store, asyncio.Event())
        result = app.archive.read(task["run_id"])
        assert result["error_code"] == "job_authority_changed"
        assert result["status"] == "failed"
        assert messages == []
        await app.close()
    asyncio.run(exercise())


def test_marker_rejection_blocks_send(tmp_path):
    fixture_db(tmp_path / "cyrene_memory.db")
    async def exercise():
        messages = []
        app = build(tmp_path, OWNER, settings(), {"stub": Stub(messages)})
        task, store = claim(app, app.prepare_job(BODY))
        store.may_dispatch = lambda *args: False
        await app.execute_job(task, store, asyncio.Event())
        assert messages == []
        assert app.archive.read(task["run_id"])["status"] == "failed"
        await app.close()
    asyncio.run(exercise())


def test_marker_runs_before_fallback_and_revocation_blocks_send():
    async def exercise():
        events = []
        class ModelError(Exception):
            info = {"http_status": 503}
        class Primary(Stub):
            async def complete(self, *args, **kw):
                events.append(("send", "primary"))
                raise ModelError()
        class Backup(Stub):
            async def complete(self, *args, **kw):
                events.append(("send", "backup"))
                return {"content": "OK"}
        def marker(alias):
            events.append(("marker", alias))
            return alias == "primary"
        attempts = []
        import time
        with pytest.raises(RuntimeError, match="dispatch denied"):
            await inference.invoke([("primary", Primary(events)), ("backup", Backup(events))],
                                   {}, [], attempts, False, time.monotonic() + 2, before_dispatch=marker)
        assert events == [("marker", "primary"), ("send", "primary"), ("marker", "backup")]
        assert len(attempts) == 1
    asyncio.run(exercise())


def test_scheduler_off_uses_original_manual_path(tmp_path):
    fixture_db(tmp_path / "cyrene_memory.db")
    async def exercise():
        messages = []
        app = build(tmp_path, OWNER, settings(False), {"stub": Stub(messages)})
        assert app is not None and app.scheduler is None
        assert await app.request("GET", "job_status", {}, None) == {"enabled": False}
        result = await app.request("POST", "submit", {}, BODY)
        await app.active
        assert app.archive.read(result["run_id"])["status"] == "completed"
        assert len(messages) == 1
        await app.close()
    asyncio.run(exercise())


def test_localchat_enabled_legacy_routes_and_bridge_remain_available(tmp_path, monkeypatch):
    """The authenticated dashboard handler executes background work outside chat lock.

    Existing HTTP tests exercise the same handler and token boundary; the
    independent R2.1 acceptance covers actual HTTP client disconnects.
    """
    from standalone import LocalChat, PAGE_API_PREFIX
    monkeypatch.delenv("CYRENE_MODEL_API_KEY", raising=False)
    token = "r21" + "z" * 40
    monkeypatch.setenv("CYRENE_ASTRBOT_BRIDGE_TOKEN", token)
    cfg = {
        "owner_user_id": OWNER,
        "models": {"default": {"model": "fixture", "base_url": "http://127.0.0.1:1/v1"}},
        "memory": {"reflection": {"enabled": False}, "embedding": {"enabled": False},
                   "memory_injection": {"enabled": False}, "core_shadow_enable": False,
                   "core_recall_pilot_enable": False},
        "astrbot_bridge": {"enabled": True, "platform_id": "test-instance", "sender_id": OWNER},
        "thinker": {**settings(), "model": "default"},
    }
    prefix = PAGE_API_PREFIX + "/thinker_"
    async def exercise():
        calls = []
        entered, release = asyncio.Event(), asyncio.Event()
        async def stalled(self, messages, tools=None, **kwargs):
            calls.append(messages)
            if len(messages) == 1:
                return {"content": "OK"}
            entered.set()
            await release.wait()
            return {"content": json.dumps(FINAL)}
        monkeypatch.setattr(sys.modules[LocalChat.__module__].ChatModel, "complete", stalled)
        chat = LocalChat(tmp_path, cfg)
        assert chat.thinker is not None
        chat.start()
        async def dashboard(method, suffix, params={}, data=None):
            return await chat.dashboard(method, prefix + suffix, params, data)
        async def wait_result(run_id):
            while True:
                result = await dashboard("GET", "result", {"run_id": run_id})
                if result["status"] not in {"accepted", "running"}:
                    return result
                await asyncio.sleep(.01)
        try:
            with sqlite3.connect(tmp_path / "cyrene_memory.db") as db:
                db.execute("INSERT INTO event_stream(id,user_id,role,content,created_at) VALUES(1,?,'user','blue',5)", (OWNER,))
                db.commit()
            submitted = await dashboard("POST", "submit", data=BODY)
            await asyncio.wait_for(entered.wait(), 3)
            assert len(calls) == 1
            assert (await dashboard("POST", "submit", data=BODY))["run_id"] == submitted["run_id"]
            assert (await dashboard("GET", "status"))["active_run_id"] == submitted["run_id"]
            stats = await asyncio.wait_for(chat.dashboard("GET", PAGE_API_PREFIX + "/stats", {}, None), 2)
            assert "tasks" in stats and not release.is_set()
            prepared = await asyncio.wait_for(chat.astrbot_memory({
                "platform_id": "test-instance", "sender_id": OWNER, "session_id": "s-demo",
                "action": "prepare", "text": "synthetic ordinary bridge turn",
            }), 2)
            assert "prefix" in prepared and not release.is_set()
            release.set()
            result = await asyncio.wait_for(wait_result(submitted["run_id"]), 5)
            assert result["status"] == "completed" and result["sources"][0]["ref"] == "event:1"
            probe = await dashboard("POST", "probe", data={"request_id": "probe"})
            assert (await asyncio.wait_for(wait_result(probe["run_id"]), 5))["status"] == "completed"
            assert len(calls) == 2
        finally:
            release.set()
            await chat.close()
    asyncio.run(exercise())


@pytest.mark.parametrize("cause", ["peer_cancel", "busy_poll"])
def test_dispatch_rechecks_after_marker(tmp_path, cause):
    fixture_db(tmp_path / "cyrene_memory.db")

    async def run():
        calls = []
        app = build(tmp_path, OWNER, settings(), {"stub": Stub(calls)})
        try:
            task, store = claim(app, app.prepare_job(BODY))
            mark = store.may_dispatch
            marked = []

            def interrupt(job, token):
                assert mark(job, token)
                if cause == "peer_cancel":
                    store.cancel(job)
                else:
                    app.scheduler.error = "database_busy"
                marked.append(job)
                return True

            store.may_dispatch = interrupt
            await app.execute_job(task, store, asyncio.Event())
            assert marked == [task["job_id"]]
            assert not calls
        finally:
            await app.close()

    asyncio.run(run())


@pytest.mark.parametrize("concurrency", [1, 2, 4])
def test_fresh_claim_can_dispatch_while_next_claim_is_pending(tmp_path, monkeypatch, concurrency):
    """A successful new lease must not inherit the previous poll's BUSY."""
    import threading

    fixture_db(tmp_path / "cyrene_memory.db")

    async def run():
        calls = []
        cfg = settings()
        cfg["scheduler"].update(concurrency=concurrency, lease_seconds=8, poll_seconds=.03)
        app = build(tmp_path, OWNER, cfg, {"stub": Stub(calls)})
        scheduler = app.scheduler
        store = scheduler.store
        payload = app.prepare_job(BODY)
        job = store.submit(payload["request_id"], payload, payload["fingerprint"], payload["timeout"])
        original_claim, original_finish = store.claim, store.finish
        claimed, pending = threading.Event(), threading.Event()
        release, finished = threading.Event(), threading.Event()

        def claim_next(*args, **kwargs):
            if claimed.is_set() and not release.is_set():
                pending.set()
                assert release.wait(8)
            row = original_claim(*args, **kwargs)
            if row is not None:
                claimed.set()
            return row

        def finish(*args, **kwargs):
            result = original_finish(*args, **kwargs)
            finished.set()
            return result

        monkeypatch.setattr(store, "claim", claim_next)
        monkeypatch.setattr(store, "finish", finish)
        lock = sqlite3.connect(app.archive.path)
        try:
            lock.execute("BEGIN IMMEDIATE")
            app.start()
            async with asyncio.timeout(4):
                while not scheduler.error:
                    await asyncio.sleep(.01)
            assert scheduler.error == "database_busy"
            assert not claimed.is_set()
            lock.rollback()
            if concurrency > 1:
                assert await asyncio.to_thread(pending.wait, 3)
            assert await asyncio.to_thread(finished.wait, 3)
            current = store.get(job["job_id"])
            assert current["status"] == "completed"
            assert current["attempt_no"] == 1 and len(calls) == 1
            assert scheduler.healthy and not scheduler.error
        finally:
            release.set()
            lock.close()
            await app.close()

    asyncio.run(run())


@pytest.mark.parametrize("concurrency", [1, 2, 4])
def test_active_lease_recovers_before_empty_queue_check(tmp_path, monkeypatch, concurrency):
    """An existing worker can send once all active leases have been checked."""
    import threading

    fixture_db(tmp_path / "cyrene_memory.db")

    async def run():
        calls = []
        cfg = settings()
        cfg["scheduler"].update(concurrency=concurrency, lease_seconds=8, poll_seconds=.03)
        app = build(tmp_path, OWNER, cfg, {"stub": Stub(calls)})
        scheduler = app.scheduler
        store = scheduler.store
        payload = app.prepare_job(BODY)
        job = store.submit(payload["request_id"], payload, payload["fingerprint"], payload["timeout"])
        mark, renew, claim_next = store.may_dispatch, store.heartbeat, store.claim
        preparing, send = threading.Event(), threading.Event()
        recovering, renewed = threading.Event(), threading.Event()
        checking, release = threading.Event(), threading.Event()

        def before_send(*args):
            preparing.set()
            assert send.wait(10)
            return mark(*args)

        def heartbeat(*args):
            valid = renew(*args)
            if recovering.is_set() and valid:
                renewed.set()
            return valid

        def empty_queue(*args):
            if renewed.is_set():
                checking.set()
                assert release.wait(8)
            return claim_next(*args)

        monkeypatch.setattr(store, "may_dispatch", before_send)
        monkeypatch.setattr(store, "heartbeat", heartbeat)
        monkeypatch.setattr(store, "claim", empty_queue)
        lock = sqlite3.connect(app.archive.path)
        try:
            app.start()
            assert await asyncio.to_thread(preparing.wait, 3)
            lock.execute("BEGIN IMMEDIATE")
            async with asyncio.timeout(3):
                while not scheduler.error:
                    await asyncio.sleep(.01)
            assert scheduler.healthy and scheduler.error == "database_busy"
            recovering.set()
            lock.rollback()
            assert await asyncio.to_thread(renewed.wait, 3)
            if concurrency > 1:
                assert await asyncio.to_thread(checking.wait, 3)
            else:
                async with asyncio.timeout(3):
                    while scheduler.error:
                        await asyncio.sleep(.01)
            send.set()
            async with asyncio.timeout(3):
                while (record := store.get(job["job_id"]))["status"] == "running":
                    await asyncio.sleep(.02)
            assert record["status"] == "completed"
            assert record["attempt_no"] == 1 and len(calls) == 1
            assert scheduler.healthy and not scheduler.error
        finally:
            lock.close()
            release.set()
            send.set()
            await app.close()

    asyncio.run(run())
