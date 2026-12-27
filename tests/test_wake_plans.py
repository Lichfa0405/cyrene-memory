"""R2.1-02. Real SQLite, virtual wall clock, no external provider."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import sqlite3
import threading
import time

import pytest

from test_r2101_execution import BODY, OWNER, Stub, build, fixture_db, settings
from test_wake_proposal import FOLLOWUP, reply

NOW = 1800000000
ONCE = dict(BODY, kind="once", reason="check receipt", due_at=NOW + 60,
            max_runs=1, interval_seconds=0)
DAILY = dict(ONCE, kind="nightly", max_runs=4, interval_seconds=86400)


def make(path, *, model=None, proposals=False, enabled=True, limit=8, owner=OWNER):
    if not (path / "cyrene_memory.db").exists():
        fixture_db(path / "cyrene_memory.db")
    cfg = settings()
    cfg["scheduler"].update(queue_limit=limit, plans={"enabled": enabled, "proposals_enabled": proposals})
    app = build(path, owner, cfg, {"stub": model or Stub([])})
    assert app
    app.scheduler.store.clock = lambda: NOW
    return app.scheduler


def tick(s, offset):
    s.store.clock = lambda: NOW + offset
    s.planner.tick()


def run_one(s):
    async def run():
        claim = s.store.claim("worker", lease_seconds=20)
        assert claim and claim["source"] == "schedule"
        await s.thinker.execute_job(claim, s.store, asyncio.Event())
        s.store.reconcile()
        return s.store.get(claim["job_id"])
    return asyncio.run(run())


@pytest.mark.parametrize("change", [
    {"kind": "auto"}, {"kind": "nightly"}, {"interval_seconds": True},
    {"kind": "interval", "interval_seconds": 59}, {"max_runs": 2}, {"max_runs": 0},
    {"due_at": NOW}, {"due_at": NOW + 40000000}, {"reason": "  "},
    {"scope_id": "foreign"}, {"priority": 1}, {"owner": "other"},
    {"filters": {"project": "outside"}}, {"source": "model"}, {"max_runs": True},
])
def test_plan_limits_and_grant(tmp_path, change):
    s = make(tmp_path)
    with pytest.raises(ValueError):
        s.planner.create({**ONCE, **change})
    assert not s.planner.listing()["plans"]


def test_repeat_submission_restart_disable_and_ownership(tmp_path):
    off = make(tmp_path, enabled=False)
    assert off.planner is None
    with off.thinker.archive.connect() as db:
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='thinker_plans'").fetchone()
    s = make(tmp_path)
    plan = s.planner.create(ONCE)
    assert s.planner.create(ONCE) == plan
    with pytest.raises(ValueError):
        s.planner.create(dict(ONCE, reason="different"))
    peer = make(tmp_path, owner="other")
    assert not peer.planner.listing()["plans"]
    with pytest.raises(KeyError):
        peer.planner.control(dict(plan_id=plan["plan_id"], action="cancel"))
    tick(s, 59)
    assert not s.store.list()
    tick(s, 65)
    off = make(tmp_path, enabled=False)
    assert off.store.claim("disabled") is None
    again = make(tmp_path)
    tick(again, 100)
    assert run_one(again)["status"] == "completed"
    assert len(again.store.list()) == 1
    assert again.planner.listing()["plans"][0]["status"] == "completed"


def test_atomic_rollback_and_duplicate_scanners(tmp_path, monkeypatch):
    s = make(tmp_path)
    other = make(tmp_path)
    s.planner.create(ONCE)
    def crash(*args):
        raise RuntimeError("interrupted between insert and advance")
    with monkeypatch.context() as patch:
        patch.setattr(s.planner, "_advance", crash)
        with pytest.raises(RuntimeError):
            tick(s, 80)
    assert s.store.list() == []
    barrier = threading.Barrier(2)
    def scan(instance):
        instance.store.clock = lambda: NOW + 85
        with instance.planner.connection() as db:
            row = db.execute("SELECT * FROM thinker_plans").fetchone()
        barrier.wait(timeout=3)
        instance.planner._due(row)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(scan, [s, other]))
    assert len(s.store.list()) == 1
    assert [x["action"] for x in s.planner.listing()["history"]] == ["queued", "created"]


def test_pause_during_read_and_cancel(tmp_path, monkeypatch):
    s = make(tmp_path)
    pid = s.planner.create(DAILY)["plan_id"]
    def control(action):
        return s.planner.control(dict(plan_id=pid, action=action))
    def pause(*args):
        control("pause")
        return "unused"
    with monkeypatch.context() as p:
        p.setattr("thinker.plans.fingerprint", pause)
        tick(s, 60)
    assert not s.store.list()
    control("resume")
    tick(s, 61)
    control("cancel")
    tick(s, 86461)
    assert [j["status"] for j in s.store.list()] == ["queued"]
    with pytest.raises(ValueError):
        control("resume")


def test_scope_drift_and_queue_backpressure(tmp_path):
    s = make(tmp_path, limit=1)
    s.planner.create(ONCE)
    s.planner.create(dict(ONCE, request_id="next"))
    tick(s, 60)
    assert len(s.store.list()) == 1
    assert run_one(s)["status"] == "completed"
    s.thinker.scopes["selected"]["until"] = 50
    tick(s, 61)
    assert len(s.store.list()) == 1
    assert s.planner.listing()["history"][0]["action"] == "blocked"


def test_coalesce_and_avoid_overlap_or_uncertain_retry(tmp_path):
    s = make(tmp_path)
    s.planner.create(dict(ONCE, kind="interval", max_runs=4, interval_seconds=60))
    tick(s, 605)
    plan = s.planner.listing()["plans"][0]
    assert plan["due_at"] == NOW + 660 and plan["remaining"] == 3
    tick(s, 660)
    assert s.planner.listing()["history"][0]["action"] == "skipped_active"
    job = s.store.claim("worker", lease_seconds=5)
    assert s.store.may_dispatch(job["job_id"], job["token"])
    s.store.clock = lambda: NOW + 720
    s.store.reconcile()
    tick(s, 720)
    assert s.store.list()[0]["status"] == "review"
    assert s.planner.listing()["plans"][0]["status"] == "paused"
    assert len(s.store.list()) == 1


def test_nightly_changes_and_empty_scope(tmp_path):
    calls = []
    s = make(tmp_path, model=Stub(calls))
    s.planner.create(DAILY)
    tick(s, 60)
    assert run_one(s)["status"] == "completed"
    tick(s, 60 + 86400)
    assert s.planner.listing()["history"][0]["action"] == "unchanged"
    with sqlite3.connect(s.thinker.source) as db:
        db.execute("UPDATE event_stream SET content='new' WHERE id=1")
    tick(s, 60 + 86400 * 2)
    assert run_one(s)["status"] == "completed"
    with sqlite3.connect(s.thinker.source) as db:
        db.execute("DELETE FROM event_stream WHERE id=1")
    tick(s, 60 + 86400 * 3)
    assert s.planner.listing()["history"][0]["action"] == "empty"
    assert len(calls) == 2 and len(s.store.list()) == 2


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_proposals_require_action_and_cannot_chain(tmp_path, decision):
    class Model(Stub):
        async def complete(self, messages, **kwargs):
            self.events.append(messages)
            return reply()
    calls = []
    s = make(tmp_path, model=Model(calls), proposals=True)
    s.planner.create(ONCE)
    tick(s, 60)
    result = run_one(s)
    assert result["status"] == "completed"
    tick(s, 61)
    tick(s, 62)
    plans = s.planner.listing()["plans"]
    assert len(plans) == 2
    proposal = plans[0]
    assert proposal["status"] == "proposed" and proposal["reason"] == FOLLOWUP["reason"]
    assert proposal["parent_job_id"] == result["job_id"]
    assert len(s.store.list()) == 1
    s.planner.control(dict(plan_id=proposal["plan_id"], action=decision))
    tick(s, 4000)
    if decision == "approve":
        assert run_one(s)["status"] == "completed"
        tick(s, 4100)
        assert len(s.planner.listing()["plans"]) == 2 and len(calls) == 2
    else:
        assert len(calls) == len(s.store.list()) == 1


def test_autonomous_scanner_and_read_only(tmp_path):
    async def run():
        calls = []
        s = make(tmp_path, model=Stub(calls))
        app = s.thinker
        def digest():
            return hashlib.sha256(app.source.read_bytes()).digest()
        before = digest()
        try:
            created = await app.request("POST", "schedule_create", {}, ONCE)
            assert created["status"] == "active"
            s.store.clock = lambda: NOW + 61
            async with asyncio.timeout(6):
                while not calls or s.store.list()[0]["status"] != "completed":
                    await asyncio.sleep(.05)
            assert len(calls) == 1 and before == digest()
            assert (await app.request("GET", "schedules", {}, None))["history"][0]["status"] == "completed"
        finally:
            await app.close()
        assert s.planner.task.done()
    asyncio.run(run())


def _compete(path, barrier, receipt):
    # Independent process, no inherited SQLite connections or event loop.
    s = make(path, limit=64)
    triggered = []
    for i in range(5):
        barrier.wait(timeout=10)
        tick(s, 70 + i)
        triggered.append(len(s.store.list()))
    receipt.put(triggered)


def test_two_processes_compete_for_sixty_slots(tmp_path):
    import multiprocessing

    ctx = multiprocessing.get_context("spawn")
    s = make(tmp_path, limit=64)
    for n in range(60):
        s.planner.create(dict(ONCE, request_id=f"wake-{n}", question=f"test {n}"))
    barrier, results = ctx.Barrier(2), ctx.Queue()
    children = [ctx.Process(target=_compete, args=(tmp_path, barrier, results)) for _ in range(2)]
    try:
        for child in children:
            child.start()
        for child in children:
            child.join(20)
            assert child.exitcode == 0
        assert [results.get(timeout=3)[-1] for _ in children] == [60, 60]
    finally:
        for child in children:
            if child.is_alive():
                child.terminate()
                child.join(5)
        results.close()
    jobs = s.store.list()
    assert len(jobs) == len({job["job_id"] for job in jobs}) == 60
    assert {job["question"] for job in jobs} == {f"test {n}" for n in range(60)}
    with s.planner.connection() as db:
        assert db.execute("""SELECT count(*),count(DISTINCT plan_id),count(DISTINCT job_id)
                             FROM thinker_wakes WHERE action='queued'""").fetchone()[:] == (60, 60, 60)
    calls = []
    restarted = make(tmp_path, model=Stub(calls))
    for _ in range(60):
        assert run_one(restarted)["status"] == "completed"
    tick(restarted, 600)
    assert len(calls) == 60
    assert restarted.store.stats() == {"completed": 60}


def test_disabled_schedule_does_not_starve_panel(tmp_path):
    s = make(tmp_path, limit=1)
    s.planner.create(ONCE)
    tick(s, 61)
    off = make(tmp_path, enabled=False, limit=1)
    payload = off.thinker.prepare_job(BODY)
    off.store.submit(payload["request_id"], payload, payload["fingerprint"], payload["timeout"])
    assert off.store.claim("manual")["source"] == "panel"
    assert off.store.stats() == {"queued": 1, "running": 1}


def test_read_error_pauses_one_plan_without_losing_other_jobs(tmp_path):
    s = make(tmp_path)
    s.planner.create(DAILY)
    s.planner.create(dict(ONCE, request_id="ordinary"))
    s.thinker.source.unlink()
    tick(s, 60)
    assert not s.thinker.source.exists()
    assert s.healthy
    assert {r["status"] for r in s.planner.listing()["plans"]} == {"paused", "completed"}
    assert s.store.stats() == {"queued": 1}
    assert "evidence_error" in [w["action"] for w in s.planner.listing()["history"]]


def test_redact_plan_before_persistence(tmp_path):
    s = make(tmp_path)
    s.planner.create(dict(ONCE, question="Check token=hiddenValue", reason="password=hiddenValue"))
    tick(s, 60)
    assert "hiddenValue" not in str(s.planner.listing())
    assert b"hiddenValue" not in s.thinker.archive.path.read_bytes()


def test_halted_scheduler_will_not_publish_overdue_wake(tmp_path):
    s = make(tmp_path)
    s.planner.create(ONCE)
    s.error = "database_busy"
    tick(s, 60)
    assert not s.store.list()
    s._halt()
    tick(s, 100)
    assert not s.store.list()
    recovered = make(tmp_path)
    tick(recovered, 110)
    assert recovered.store.stats() == {"queued": 1}


@pytest.mark.parametrize("disappears", [True, False])
def test_nightly_uses_executed_snapshot(tmp_path, disappears):
    calls = []
    s = make(tmp_path, model=Stub(calls))
    s.planner.create(DAILY)
    tick(s, 60)
    with sqlite3.connect(s.thinker.source) as db:
        original = db.execute("SELECT * FROM event_stream WHERE id=1").fetchone()
        if disappears:
            db.execute("DELETE FROM event_stream WHERE id=1")
        else:
            db.execute("UPDATE event_stream SET content='replacement' WHERE id=1")
    result = run_one(s)
    assert result["status"] == ("insufficient" if disappears else "completed")
    tick(s, 86460)
    assert s.planner.listing()["history"][0]["action"] == ("empty" if disappears else "unchanged")
    s = make(tmp_path, model=Stub(calls))
    with sqlite3.connect(s.thinker.source) as db:
        db.execute("INSERT OR REPLACE INTO event_stream VALUES(?,?,?,?,?)", original)
    tick(s, 172860)
    assert run_one(s)["status"] == "completed"
    assert len(calls) == (1 if disappears else 2)


def test_resume_cancelled_before_claim_keeps_future_phase(tmp_path):
    s = make(tmp_path)
    plan = s.planner.create(dict(ONCE, kind="interval", interval_seconds=60, max_runs=4))
    tick(s, 60)
    first = s.store.list()[0]["job_id"]
    s.store.cancel(first)
    tick(s, 125)
    assert s.planner.listing()["plans"][0]["status"] == "paused"
    resumed = s.planner.control(dict(plan_id=plan["plan_id"], action="resume"))
    assert resumed["due_at"] == NOW + 180
    tick(s, 179)
    assert len(s.store.list()) == 1
    tick(s, 180)
    assert run_one(s)["status"] == "completed"
    assert s.store.get(first)["status"] == "cancelled"
    assert any(w["job_id"] == first for w in s.planner.listing()["history"])


def test_expired_offer_releases_capacity_and_stays_visible(tmp_path):
    class Model(Stub):
        async def complete(self, messages, **kwargs):
            return reply()
    s = make(tmp_path, model=Model([]), proposals=True)
    s.planner.create(ONCE)
    tick(s, 60)
    run_one(s)
    tick(s, 61)
    offer = s.planner.listing()["plans"][0]
    assert offer["status"] == "proposed"
    for n in range(99):
        s.planner.create(dict(ONCE, request_id=f"future-{n}", due_at=NOW + 5000000))
    new = dict(ONCE, request_id="new", due_at=NOW + 5000000)
    with pytest.raises(ValueError, match="上限"):
        s.planner.create(new)
    s.store.clock = lambda: offer["due_at"]
    assert s.planner.create(new)["status"] == "active"
    assert offer in s.planner.listing()["plans"]
    with pytest.raises(ValueError, match="过期"):
        s.planner.control(dict(plan_id=offer["plan_id"], action="approve"))


def test_full_queue_rotates_checks_without_consuming_due_jobs(tmp_path):
    s = make(tmp_path, limit=1)
    pid = s.planner.create(DAILY)["plan_id"]
    tick(s, 60)
    run_one(s)
    for n in range(20):
        s.planner.create(dict(ONCE, request_id=f"waiting-{n}", due_at=NOW + 120))
    tick(s, 120)
    for t in range(86460, 86463):
        tick(s, t)
    assert len(s.store.list()) == 2
    assert any(w["plan_id"] == pid and w["action"] == "unchanged"
               for w in s.planner.listing()["history"])
    assert sum(p["status"] == "active" for p in s.planner.listing()["plans"]) == 20


@pytest.mark.parametrize("human_count,first_offset,expected", [
    (100, -0.001, "计划已达上限"),  # reclaimed slot, then a clock rollback
    (99, -0.001, "approved"),     # the live proposal already occupies slot 100
    (99, 0, "建议过期或未启用"),
    (99, 0.001, "建议过期或未启用"),
])
def test_approval_one_instant_for_expiry_capacity_and_receipt(
        tmp_path, human_count, first_offset, expected):
    class Model(Stub):
        async def complete(self, messages, **kwargs):
            self.events.append(messages)
            return reply()

    calls = []
    s = make(tmp_path, model=Model(calls), proposals=True)
    s.planner.create(ONCE)
    tick(s, 60)
    assert run_one(s)["status"] == "completed"
    tick(s, 61)
    offer = s.planner.listing()["plans"][0]
    assert offer["status"] == "proposed"
    due = offer["due_at"]
    s.store.clock = lambda: due
    for n in range(human_count):
        s.planner.create(dict(ONCE, request_id=f"human-{n}", due_at=due + 600))

    # Deliberately straddle expiry inside one transaction. No SQLite state
    # is mocked. Count the committed plans rather than a cached UI view.
    first = due + first_offset
    samples = iter([first])
    s.store.clock = lambda: next(samples, due + 0.001)
    request = {"plan_id": offer["plan_id"], "action": "approve"}
    if expected == "approved":
        assert s.planner.control(request)["status"] == "active"
    else:
        with pytest.raises(ValueError, match=expected):
            s.planner.control(request)
    with s.planner.connection() as db:
        count = db.execute("""SELECT count(*) FROM thinker_plans
            WHERE owner=? AND status IN ('active','paused')""", (s.planner.owner,)).fetchone()[0]
        receipts = db.execute("""SELECT at FROM thinker_wakes WHERE owner=? AND plan_id=?
            AND action='approved'""", (s.planner.owner, offer["plan_id"])).fetchall()
        state = s.planner._row(db, offer["plan_id"])["status"]
    approved = expected == "approved"
    assert count == human_count + int(approved) <= 100
    assert [r["at"] for r in receipts] == ([first] if approved else [])
    assert state == ("active" if approved else "proposed")
    assert len(calls) == len(s.store.list()) == 1
