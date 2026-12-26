"""Independent R2.1-01 acceptance. All fixtures and model replies fabricated."""
import asyncio
from contextlib import closing
from copy import deepcopy
import hashlib
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from threading import Thread

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from thinker import build
from thinker.archive import Archive

OWNER = "fixture-curator"
SCOPE = {"sources": ["event"], "since": 0, "until": 4102444800,
         "projects": {"museum": ["event:1"]}}
ANS = {"action": "final", "reason": "Recorded material", "conclusion": "The display is amber.",
       "unknown": "Installation unconfirmed", "refs": ["event:1"]}
ACTIVE = {"queued", "running", "accepted", "cancelling"}
TERMINAL = {"completed", "insufficient", "failed", "cancelled", "timed_out", "interrupted", "review"}


def seed(path):
    with closing(sqlite3.connect(path / "cyrene_memory.db")) as db:
        db.executescript("""
        CREATE TABLE event_stream(id INTEGER PRIMARY KEY,user_id TEXT,created_at REAL,role TEXT,content TEXT);
        INSERT INTO event_stream VALUES(1,'fixture-curator',100,'user','The museum display is amber.');
        INSERT INTO event_stream VALUES(2,'rival-curator',101,'user','PRIVATE_NEGATIVE_CONTROL');
        """)
        db.commit()


def settings(**scheduler):
    return {"enabled": True, "model": "fixture", "timeout_seconds": 2,
            "scopes": {"gallery": deepcopy(SCOPE)}, "retrieval": {"max_rounds": 0},
            "scheduler": {"enabled": True, "concurrency": 1, "queue_limit": 12,
                          "lease_seconds": 2, "poll_seconds": 0.05, **scheduler}}


def request(i):
    return {"request_id": f"case-{i}", "question": f"Exhibit {i}", "scope_id": "gallery"}


def question(messages):
    data = json.loads(messages[-1]["content"])
    assert "PRIVATE_NEGATIVE_CONTROL" not in json.dumps(data)
    return data["question"]


class Reply(dict):
    info = {"usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
            "finish_reason": "stop"}


class Model:
    model = "fixture-only"
    def __init__(self, hold=()):
        self.shared = {"calls": [], "completions": [],
                       "gates": {q: asyncio.Event() for q in hold},
                       "active": 0, "peak": 0}

    async def complete(self, messages, tools=None, **kw):
        assert tools is None
        q = question(messages)
        state = self.shared
        state["calls"].append(q)
        state["active"] += 1
        state["peak"] = max(state["peak"], state["active"])
        try:
            if q in state["gates"]:
                await state["gates"][q].wait()
            state["completions"].append(q)
            return Reply(content=json.dumps(ANS))
        finally:
            state["active"] -= 1

    @property
    def calls(self):
        return self.shared["calls"]

    def release(self, q):
        self.shared["gates"][q].set()

    def release_all(self):
        for gate in self.shared["gates"].values():
            gate.set()


async def until(check, sec=8):
    async with asyncio.timeout(sec):
        while not (out := await check()):
            await asyncio.sleep(.025)
        return out


async def async_value(value):
    return value()


def app(path, model, **opts):
    a = build(path, OWNER, settings(**opts), {"fixture": model})
    assert a is not None
    return a


async def submit(a, i):
    t = await a.request("POST", "job_submit", {}, request(i))
    assert isinstance(t["job_id"], str)
    return t["job_id"]


async def detail(a, j):
    return await a.request("GET", "job_detail", {"job_id": j}, None)


async def terminal(a, j):
    async def ready():
        row = await detail(a, j)
        return row if row["status"] in TERMINAL else None
    return await until(ready)


async def entered(model, q):
    await until(lambda: async_value(lambda: q in model.calls))


def exercise(f):
    asyncio.run(f())


def committed_claims(path, *, all_completed=False):
    """Read actual persisted attempt INSERT order, independent of workers.

    The store inserts the attempt inside its serialized BEGIN IMMEDIATE
    claim transaction. Its SQLite rowid orders these durable inserts (no
    timestamp ties); a separate read-only connection sees only committed rows.
    Neither model arrival order nor completion order establishes this FIFO.
    """
    uri = (path / "thinker.db").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        rows = db.execute("""
            SELECT a.rowid, a.job_id, j.request_id, a.attempt_no,
                   a.status, a.may_dispatch
            FROM thinker_job_attempts a LEFT JOIN thinker_jobs j
                ON j.job_id = a.job_id ORDER BY a.rowid
        """).fetchall()
    assert len({row[0] for row in rows}) == len(rows)
    if all_completed:
        assert all(row[4:] == ("completed", 1) for row in rows)
    return [row[1:4] for row in rows]


def expected_claims(job_ids, labels):
    return [(job_id, f"case-{label}", 1)
            for job_id, label in zip(job_ids, labels, strict=True)]


def test_J02_fifo_and_J18_idle(tmp_path):
    seed(tmp_path)
    async def run():
        m = Model(["Exhibit A"])
        a = app(tmp_path, m)
        try:
            await a.request("GET", "job_status", {}, None)
            await asyncio.sleep(.15)
            assert m.calls == []
            ja = await submit(a, "A")
            await entered(m, "Exhibit A")
            jb, jc = await submit(a, "B"), await submit(a, "C")
            assert (await detail(a, jb))["status"] == "queued"
            assert (await detail(a, jc))["status"] == "queued"
            assert committed_claims(tmp_path) == expected_claims([ja], "A")
            m.release("Exhibit A")
            for j in (ja, jb, jc):
                assert (await terminal(a, j))["status"] == "completed"
            assert m.calls == ["Exhibit A", "Exhibit B", "Exhibit C"]
            assert committed_claims(tmp_path, all_completed=True) == expected_claims([ja, jb, jc], "ABC")
            assert m.shared["completions"] == m.calls
            await asyncio.sleep(.15)
            assert m.calls == ["Exhibit A", "Exhibit B", "Exhibit C"]
            assert m.shared["peak"] == 1
        finally:
            m.release_all()
            await a.close()
    exercise(run)


def test_J03_expedite_and_J06_cancel_queued(tmp_path):
    seed(tmp_path)
    async def run():
        m = Model(["Exhibit A"])
        a = app(tmp_path, m)
        try:
            ja = await submit(a, "A")
            await entered(m, "Exhibit A")
            jb, jc, jd = [await submit(a, i) for i in "BCD"]
            await a.request("POST", "job_expedite", {}, {"job_id": jc})
            await a.request("POST", "job_cancel", {}, {"job_id": jd})
            assert (await terminal(a, jd))["status"] == "cancelled"
            m.release("Exhibit A")
            for j in (ja, jc, jb):
                assert (await terminal(a, j))["status"] == "completed"
            assert m.calls == ["Exhibit A", "Exhibit C", "Exhibit B"]
            assert (await detail(a, jd))["status"] == "cancelled"
        finally:
            m.release_all()
            await a.close()
    exercise(run)


@pytest.mark.parametrize("slow_a", [False, True], ids=["normal", "B-arrives-first"])
def test_J04_concurrency(tmp_path, monkeypatch, slow_a):
    seed(tmp_path)
    async def run():
        m = Model(["Exhibit A", "Exhibit B"])
        a = app(tmp_path, m, concurrency=2)
        allow_a = asyncio.Event()
        a_waiting = asyncio.Event()
        if slow_a:
            # Delay only A's pre-model execution, *after* its real claim.
            # Both scheduler workers remain concurrent; the normal store,
            # inference path and dispatch fencing are exercised unchanged.
            execute = a.execute_job

            async def delayed_execute(claim, store, cancelled):
                if claim["payload"]["question"] == "Exhibit A":
                    a_waiting.set()
                    await allow_a.wait()
                return await execute(claim, store, cancelled)

            monkeypatch.setattr(a, "execute_job", delayed_execute)
        try:
            js = [await submit(a, i) for i in "ABCD"]
            if slow_a:
                await asyncio.wait_for(a_waiting.wait(), timeout=8)
                await entered(m, "Exhibit B")
                # B arrived while A is still preparing; the actual claim
                # transactions nevertheless committed A, then B.
                assert m.calls == ["Exhibit B"]
                assert committed_claims(tmp_path) == expected_claims(js[:2], "AB")
                assert [(await detail(a, j))["status"] for j in js[2:]] == [
                    "queued", "queued"]
                allow_a.set()
            await entered(m, "Exhibit A")
            await entered(m, "Exhibit B")
            assert committed_claims(tmp_path) == expected_claims(js[:2], "AB")
            # Arrival order is not a FIFO contract at concurrency=2.
            assert sorted(m.calls) == ["Exhibit A", "Exhibit B"]
            if slow_a:
                assert m.calls == ["Exhibit B", "Exhibit A"]
            assert m.shared["active"] == m.shared["peak"] == 2
            assert m.shared["completions"] == []
            assert [(await detail(a, j))["status"] for j in js[2:]] == ["queued", "queued"]
            if slow_a:
                # Make model completion independently observable: despite
                # arriving second, A can finish while B is still held.
                m.release("Exhibit A")
                assert (await terminal(a, js[0]))["status"] == "completed"
                assert m.shared["completions"][0] == "Exhibit A"
                assert "Exhibit B" not in m.shared["completions"]
            m.release_all()
            for j in js:
                assert (await terminal(a, j))["status"] == "completed"
            assert committed_claims(tmp_path, all_completed=True) == expected_claims(js, "ABCD")
            expected = ["Exhibit A", "Exhibit B", "Exhibit C", "Exhibit D"]
            assert sorted(m.calls) == expected
            # A completion is distinct from arrival and may also be out
            # of order. Require each exactly once, no order constraint.
            assert sorted(m.shared["completions"]) == expected
            assert len(m.calls) == 4 and m.shared["peak"] == 2
        finally:
            allow_a.set()
            m.release_all()
            await a.close()
    exercise(run)


def test_J05_idempotent_concurrent_submit(tmp_path):
    seed(tmp_path)
    async def run():
        m = Model(["Exhibit A"])
        a = app(tmp_path, m)
        try:
            j1, j2, j3 = await asyncio.gather(*(submit(a, "A") for _ in range(3)))
            assert j1 == j2 == j3
            await entered(m, "Exhibit A")
            with pytest.raises((ValueError, KeyError)):
                await a.request("POST", "job_submit", {}, {**request("A"), "question": "different"})
            m.release_all()
            assert (await terminal(a, j1))["status"] == "completed"
            assert await submit(a, "A") == j1
            assert m.calls == ["Exhibit A"]
        finally:
            m.release_all()
            await a.close()
    exercise(run)


def test_J07_cancel_late_answer(tmp_path):
    seed(tmp_path)
    async def run():
        m = Model(["Exhibit A"])
        a = app(tmp_path, m)
        try:
            j = await submit(a, "A")
            await entered(m, "Exhibit A")
            await a.request("POST", "job_cancel", {}, {"job_id": j})
            m.release_all()
            cancelled = await terminal(a, j)
            assert cancelled["status"] == "cancelled"
            await asyncio.sleep(.15)
            late = await detail(a, j)
            assert late["status"] == "cancelled"
            assert not (late.get("result") or {}).get("conclusion")
            assert m.calls == ["Exhibit A"]
        finally:
            m.release_all()
            await a.close()
    exercise(run)


def test_J13_timeout_queue_releases(tmp_path):
    seed(tmp_path)
    async def run():
        m = Model(["Exhibit A"])
        a = app(tmp_path, m)
        try:
            ja = await submit(a, "A")
            await entered(m, "Exhibit A")
            jb = await submit(a, "B")
            assert (await terminal(a, ja))["status"] == "timed_out"
            m.release_all()
            assert (await terminal(a, jb))["status"] == "completed"
            assert (await detail(a, ja))["status"] == "timed_out"
            assert m.calls == ["Exhibit A", "Exhibit B"]
        finally:
            m.release_all()
            await a.close()
    exercise(run)


def test_J14_readonly_and_J17_disabled(tmp_path):
    seed(tmp_path)
    db = tmp_path / "cyrene_memory.db"
    def snapshot():
        with closing(sqlite3.connect(db)) as conn:
            return hashlib.sha256(db.read_bytes()).hexdigest(), list(conn.iterdump())
    before = snapshot()
    async def run():
        m = Model()
        a = app(tmp_path, m)
        j = await submit(a, "A")
        r = await terminal(a, j)
        assert r["status"] == "completed"
        assert r["run_id"]
        assert (await a.request("GET", "result", {"run_id": r["run_id"]}, None))["conclusion"] == ANS["conclusion"]
        await a.close()
        assert snapshot() == before
        disabled = build(tmp_path, OWNER, {k:v for k,v in settings().items() if k != "scheduler"},
                         {"fixture": m})
        assert disabled is not None
        try:
            with pytest.raises((KeyError, ValueError)):
                await submit(disabled, "B")
            t = await disabled.request("POST", "submit", {}, request("B"))
            await disabled.active
            assert (await disabled.request("GET", "result", {"run_id": t["run_id"]}, None))["status"] == "completed"
        finally:
            await disabled.close()
        assert m.calls == ["Exhibit A", "Exhibit B"]
        assert snapshot() == before
    exercise(run)


class FileModel:
    """Subprocess fake records exactly one durable line per accepted dispatch."""
    model = "file-fixture"
    def __init__(self, path, hold=False):
        self.path = path
        self.hold = hold

    async def complete(self, messages, tools=None, **kw):
        import os
        q = question(messages)
        with open(self.path / "dispatch.log", "a") as f:
            f.write(q + "\n")
            f.flush()
            os.fsync(f.fileno())
        if self.hold:
            await asyncio.Event().wait()
        return Reply(content=json.dumps(ANS))


def child_active(path):
    async def run():
        a = app(path, FileModel(path, hold=True))
        ja = await submit(a, "kill")
        await until(lambda: async_value(lambda: (path / "dispatch.log").exists()))
        jb = await submit(a, "queued")
        # Atomically publish the IDs only after both job submissions are durable.
        marker = path / "ids.tmp"
        marker.write_text(json.dumps([ja, jb]))
        marker.rename(path / "ids.json")
        await asyncio.Event().wait()
    exercise(run)


def wait_file(path, child, seconds=12):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists():
            return json.loads(path.read_text())
        if child.poll() is not None:
            pytest.fail(f"fixture subprocess exited {child.returncode}")
        time.sleep(.02)
    pytest.fail("fixture subprocess never reached durable marker")


def test_J08_J09_actual_kill_restart_and_confirmed_retry(tmp_path):
    seed(tmp_path)
    child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--worker", str(tmp_path)])
    try:
        first, queued = wait_file(tmp_path / "ids.json", child)
        assert (tmp_path / "dispatch.log").read_text().splitlines() == ["Exhibit kill"]
        child.kill()
        assert child.wait(timeout=5) < 0
        async def run():
            a = app(tmp_path, FileModel(tmp_path))
            try:
                # Request establishes scheduler startup, not user confirmation.
                assert await submit(a, "kill") == first
                assert (await terminal(a, queued))["status"] == "completed"
                stopped = await terminal(a, first)
                assert stopped["status"] in {"interrupted", "review"}
                assert (tmp_path / "dispatch.log").read_text().splitlines() == ["Exhibit kill", "Exhibit queued"]
                attempt = stopped["attempt_no"]
                with pytest.raises((ValueError, KeyError)):
                    await a.request("POST", "job_resume", {}, {"job_id": first,
                                      "expected_attempt": attempt, "confirmed": False})
                await a.request("POST", "job_resume", {}, {"job_id": first,
                                  "expected_attempt": attempt, "confirmed": True})
                done = await terminal(a, first)
                assert done["status"] == "completed" and done["attempt_no"] > attempt
                assert (tmp_path / "dispatch.log").read_text().splitlines() == ["Exhibit kill", "Exhibit queued", "Exhibit kill"]
                with pytest.raises((ValueError, KeyError)):
                    await a.request("POST", "job_resume", {}, {"job_id": first,
                                      "expected_attempt": attempt, "confirmed": True})
                assert len((tmp_path / "dispatch.log").read_text().splitlines()) == 3
            finally:
                await a.close()
        exercise(run)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


def test_J12_two_scheduler_instances_compete(tmp_path):
    seed(tmp_path)
    async def run():
        m = Model(["Exhibit A"])
        a, b = app(tmp_path, m), app(tmp_path, m)
        try:
            await a.request("GET", "job_status", {}, None)
            await b.request("GET", "job_status", {}, None)
            ja, duplicate = await asyncio.gather(submit(a, "A"), submit(b, "A"))
            assert ja == duplicate
            await entered(m, "Exhibit A")
            jb = await submit(b, "B")
            await asyncio.sleep(.2)
            assert (await detail(b, jb))["status"] == "queued" and m.calls == ["Exhibit A"]
            m.release_all()
            assert (await terminal(b, ja))["status"] == "completed"
            assert (await terminal(a, jb))["status"] == "completed"
            assert m.calls == ["Exhibit A", "Exhibit B"]
        finally:
            m.release_all()
            await a.close()
            await b.close()
    exercise(run)


def test_J16_old_schema_archive_upgrade(tmp_path):
    seed(tmp_path)
    archive = Archive(tmp_path, OWNER)
    # No scheduler tables existed on the old release. Assert old schema explicitly
    # before using the old archive API, retained for backwards compatibility.
    with closing(sqlite3.connect(tmp_path / "thinker.db")) as db:
        assert {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} == {"thinker_runs"}
    t, fresh = archive.reserve("old-request", "gallery", "old-question", "old-model", False)
    assert fresh
    old_id = t["run_id"]
    assert archive.transition(old_id, "completed", conclusion="historic answer",
                              sources=[{"ref":"event:1", "quote":"historic evidence"}])
    async def run():
        a = app(tmp_path, Model())
        try:
            j = await submit(a, "new")
            assert (await terminal(a, j))["status"] == "completed"
            history = await a.request("GET", "result", {"run_id": old_id}, None)
            assert (history["run_id"], history["question"], history["conclusion"], history["status"]) == (old_id, "old-question", "historic answer", "completed")
            assert history["sources"] == [{"ref":"event:1","quote":"historic evidence"}]
        finally:
            await a.close()
        b = app(tmp_path, Model())
        try:
            history = await b.request("GET", "result", {"run_id": old_id}, None)
            assert history["conclusion"] == "historic answer" and history["status"] == "completed"
        finally:
            await b.close()
    exercise(run)


def test_J01_http_disconnect_and_J15_chat_bridge(tmp_path, monkeypatch):
    from standalone import BRIDGE_PATH, PAGE_API_PREFIX, LocalChat, LocalHTTPServer
    bridge_token = "fixture" + "q" * 45
    monkeypatch.setenv("CYRENE_ASTRBOT_BRIDGE_TOKEN", bridge_token)
    monkeypatch.delenv("CYRENE_MODEL_API_KEY", raising=False)
    cfg = {"owner_user_id": OWNER,
           "models": {"fixture": {"model": "fixture", "base_url": "http://127.0.0.1:1/v1"},
                      "default": {"model": "fixture", "base_url": "http://127.0.0.1:1/v1"}},
           "memory": {"reflection": {"enabled": False}, "embedding": {"enabled": False},
                      "memory_injection": {"enabled": False}, "core_shadow_enable": False,
                      "core_recall_pilot_enable": False},
           "astrbot_bridge": {"enabled": True, "platform_id": "fixture-instance", "sender_id": OWNER},
           "thinker": settings()}
    identity = {"platform_id": "fixture-instance", "sender_id": OWNER, "session_id": "fixture-2"}
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def model(self, messages, tools=None, **kw):
            # Ordinary chat has a normal plain-text prompt, thinker sends JSON.
            try:
                payload = json.loads(messages[-1]["content"])
            except (ValueError, TypeError):
                return {"content": "normal-chat-fixture"}
            if not isinstance(payload, dict) or "question" not in payload:
                return {"content": "normal-chat-fixture"}
            calls.append(payload["question"])
            entered.set()
            await release.wait()
            return {"content": json.dumps(ANS)}
        monkeypatch.setattr(sys.modules[LocalChat.__module__].ChatModel, "complete", model)
        chat = LocalChat(tmp_path, cfg)
        try:
            with closing(sqlite3.connect(tmp_path / "cyrene_memory.db")) as conn:
                conn.execute("INSERT INTO event_stream(id,user_id,role,content,created_at) VALUES(1,?,'user','The museum display is amber.',100)", (OWNER,))
                conn.commit()
            with LocalHTTPServer(0, chat) as server:
                thread = Thread(target=server.serve_forever, args=(.05,), daemon=True)
                thread.start()
                prefix = PAGE_API_PREFIX + "/thinker_"
                # Every exchange opens and fully closes a TCP connection; the first client
                # is gone before the provider is allowed to complete the background job.
                def exchange(path, body, token):
                    headers = {"Content-Type": "application/json"}
                    if token:
                        headers["Authorization"] = "Bearer " + token
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as conn:
                        raw = json.dumps(body).encode() if body is not None else None
                        conn.request("POST" if raw else "GET", path, raw, headers)
                        result = conn.getresponse()
                        return result.status, json.loads(result.read())
                async def http(path, body=None, token=server.token, expect=(200,)):
                    status, data = await asyncio.to_thread(exchange, path, body, token)
                    assert status in expect, (path, status, data)
                    return data
                try:
                    await http(prefix + "job_submit", request("HTTP"), token=None, expect=(403,))
                    await http(prefix + "job_status", token=bridge_token, expect=(403,))
                    ticket = await http(prefix + "job_submit", request("HTTP"))
                    j = ticket["job_id"]
                    await asyncio.wait_for(entered.wait(), 5)
                    assert calls == ["Exhibit HTTP"]
                    assert (await http("/api/chat", {"session":"fedcba9876543210fedcba9876543210","text":"Ordinary chat test"}))["reply"] == "normal-chat-fixture"
                    assert "prefix" in await http(BRIDGE_PATH, {**identity, "action":"prepare", "text":"Bridge test"}, token=bridge_token)
                    assert "tasks" in await http(PAGE_API_PREFIX + "/stats")
                    await http(BRIDGE_PATH, {**identity,"action":"page","method":"GET","suffix":"thinker_jobs"}, token=bridge_token, expect=(403,404))
                    assert not release.is_set()
                    release.set()
                    async def completed():
                        result = await http(prefix + "job_detail?job_id=" + j)
                        return result if result["status"] in TERMINAL else None
                    result = await until(completed)
                    assert result["status"] == "completed"
                    assert calls == ["Exhibit HTTP"]
                    assert (await http(prefix+"job_detail?job_id="+j))["status"] == "completed"
                finally:
                    release.set()
                    await asyncio.to_thread(server.shutdown)
                    thread.join()
        finally:
            await chat.close()
    exercise(run)


def store_fixture(path):
    from thinker.job_store import JobStore
    # Deterministic virtual clock tests actual SQL lease expiry/CAS without wall sleep.
    now = [100.0]
    store = JobStore(Archive(path, OWNER, jobs_enabled=True), queue_limit=8,
                     clock=lambda: now[0])
    payload = {"question":"Exhibit stored", "scope_id":"gallery", "model":"fixture",
               "prompt":"", "selected_scope":deepcopy(SCOPE)}
    t = store.submit("stored-request", payload, "a" * 64, 10)
    return store, now, t["job_id"]


def test_J10_completed_archive_reconciliation(tmp_path):
    store, now, j = store_fixture(tmp_path)
    attempt = store.claim("worker-A", concurrency=1, lease_seconds=2)
    assert attempt["job_id"] == j
    token, run_id = attempt["token"], attempt["run_id"]
    assert store.may_dispatch(j, token)
    archive = store.bound_archive(j, token)
    assert archive.transition(run_id, "completed", conclusion="durable result",
                              sources=[{"ref":"event:1","quote":"amber"}])
    # Pretend the scheduler died before acknowledging the completed archive.
    # No finish() call; use an independent store and expired original lease.
    now[0] += 3
    from thinker.job_store import JobStore
    recovered = JobStore(Archive(tmp_path, OWNER, jobs_enabled=True), queue_limit=8,
                         clock=lambda: now[0])
    recovered.reconcile()
    row = recovered.get(j)
    assert row["status"] == "completed" and row["run_id"] == run_id
    assert recovered.claim("worker-B", concurrency=1, lease_seconds=2) is None
    assert Archive(tmp_path, OWNER, jobs_enabled=True).read(run_id)["conclusion"] == "durable result"


def test_J11_expired_worker_fence(tmp_path):
    store, now, j = store_fixture(tmp_path)
    attempt = store.claim("worker-A", concurrency=1, lease_seconds=2)
    token, run_id = attempt["token"], attempt["run_id"]
    archive = store.bound_archive(j, token)
    assert store.may_dispatch(j, token)
    now[0] += 3
    store.reconcile()
    assert store.get(j)["status"] in {"interrupted", "review"}
    assert store.claim("worker-B", concurrency=1, lease_seconds=2) is None
    assert store.heartbeat(j, token, lease_seconds=2) is False
    assert store.may_dispatch(j, token) is False
    assert archive.transition(run_id,"completed",conclusion="forbidden stale result") is False
    assert store.get(j)["status"] in {"interrupted", "review"}
    assert not Archive(tmp_path, OWNER, jobs_enabled=True).read(run_id).get("conclusion")


if __name__ == "__main__" and sys.argv[1:2] == ["--worker"]:
    child_active(Path(sys.argv[2]))
