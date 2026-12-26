"""Independent temporary-db tests for durable claims and fenced archive writes."""
import concurrent.futures
import hashlib
import pathlib
import sqlite3
import sys

import pytest

sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
from thinker.archive import Archive
from thinker.job_store import JobStore


def payload(question):
    return {"question":question,"scope_id":"scope","model":"stub","prompt":"",
            "selected_scope":{"event_ids":[1],"task_ids":[],"since":0,"until":9999999999}}


def submit(store,key,question=None,priority=0):
    return store.submit(key,payload(question or key),hashlib.sha256((question or key).encode()).hexdigest(),
                        30,priority=priority)


class Clock:
    def __init__(self):
        self.now=1700000000
    def __call__(self):
        return self.now


@pytest.fixture
def store(tmp_path):
    return JobStore(Archive(tmp_path,"owner",jobs_enabled=True),queue_limit=3,clock=Clock())


def test_fifo_priority_idempotence_cap_and_queued_cancel(store):
    a=submit(store,"a")
    b=submit(store,"b")
    c=submit(store,"c")
    assert submit(store,"a")["job_id"]==a["job_id"]
    with pytest.raises(ValueError): submit(store,"a","different")
    with pytest.raises(ValueError): submit(store,"overflow")
    assert store.expedite(c["job_id"])["priority"]==1
    first=store.claim("worker")
    assert first["job_id"]==c["job_id"]
    assert store.claim("other") is None
    assert store.cancel(b["job_id"])["status"]=="cancelled"
    proxy=store.bound_archive(first["job_id"],first["token"])
    assert proxy.transition(first["run_id"],"completed",conclusion="ok")
    assert store.finish(first["job_id"],first["token"],"completed")
    assert store.claim("worker")["job_id"]==a["job_id"]


def test_claim_competition_and_lease_fences(store,tmp_path):
    jobs=[submit(store,k) for k in ("a","b")]
    other=JobStore(Archive(tmp_path,"owner",jobs_enabled=True),clock=store.clock)
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        result=list(pool.map(lambda pair:pair[1].claim(pair[0],1,10),
                             [("one",store),("two",other)]))
    assert sum(r is not None for r in result)==1
    first=next(r for r in result if r)
    key,token,run=first["job_id"],first["token"],first["run_id"]
    assert store.heartbeat(key,token,10)
    assert store.may_dispatch(key,token)
    proxy=store.bound_archive(key,token)
    assert proxy.transition(run,"running",evidence=[{"ref":"event:1"}])
    store.clock.now+=11
    assert not proxy.transition(run,"completed",conclusion="late")
    assert not store.may_dispatch(key,token)
    assert store.reconcile()==1
    assert store.get(key)["status"]=="review"
    assert store.get(key)["attempts"][0]["may_dispatch"]==1
    assert store.archive.read(run)["status"]=="interrupted"
    assert store.archive.read(run)["evidence"]==[{"ref":"event:1"}]
    # Other queued job may proceed; interrupted attempt never auto claims.
    second=store.claim("two")
    assert second["job_id"]!=key
    with pytest.raises(ValueError): store.retry(key,1,False)
    assert store.retry(key,1,True)["status"]=="queued"
    with pytest.raises(ValueError): store.retry(key,1,True)
    assert store.bound_archive(second["job_id"],second["token"]).transition(second["run_id"],"completed")
    assert store.finish(second["job_id"],second["token"],"completed")
    retry=store.claim("new")
    assert retry["job_id"]==key and retry["attempt_no"]==2 and retry["run_id"]!=run
    assert not proxy.transition(run,"completed") and not store.finish(key,token,"completed")
    assert not store.archive.cancel(retry["run_id"]) # generic archive can't bypass fence
    assert not store.may_dispatch(key,token)
    with pytest.raises(ValueError):
        store.cancel(key,expected_attempt=1,expected_run_id=run)
    assert store.get(key)["status"]=="running"


def test_restart_preserves_queue_and_reconciles_archived_completion(store,tmp_path):
    first=submit(store,"first")
    second=submit(store,"second")
    current=store.claim("one")
    assert store.bound_archive(current["job_id"],current["token"]).transition(current["run_id"],"completed",
                                  usage={"total_tokens":8},conclusion="persisted")
    recovered=JobStore(Archive(tmp_path,"owner",jobs_enabled=True),clock=store.clock)
    assert recovered.reconcile()==1
    assert recovered.get(first["job_id"])["status"]=="completed"
    assert recovered.get(first["job_id"])["usage"]=={"total_tokens":8}
    new=recovered.claim("two")
    assert new["job_id"]==second["job_id"]
    assert recovered.archive.read(current["run_id"])["conclusion"]=="persisted"


def test_cancel_running_holds_lease_until_drained(store):
    first=submit(store,"first"); submit(store,"second")
    claim=store.claim("worker")
    key,token,run=claim["job_id"],claim["token"],claim["run_id"]
    assert store.may_dispatch(key,token)
    assert store.cancel(first["job_id"])["status"]=="cancelling"
    assert not store.heartbeat(key,token)
    assert not store.may_dispatch(key,token)
    assert not store.bound_archive(key,token).transition(run,"completed")
    assert store.claim("other") is None
    assert store.finish(key,token,"review")
    assert store.get(key)["status"]=="cancelled"
    assert store.archive.read(run)["status"]=="cancelled"
    assert store.claim("other") is not None


def test_pre_dispatch_interruption_no_automatic_replay(store):
    a=submit(store,"a"); claim=store.claim("worker")
    store.clock.now+=11
    assert store.reconcile()==1
    assert store.get(a["job_id"])["status"]=="interrupted"
    assert store.claim("worker") is None
    assert store.archive.read(claim["run_id"])["status"]=="interrupted"


def test_migration_preserve_legacy_history_default_and_mode_collision(tmp_path):
    old=Archive(tmp_path,"owner")
    legacy,fresh=old.reserve("legacy","scope","prior","stub",False)
    assert fresh
    old.transition(legacy["run_id"],"completed",conclusion="historic")
    store=JobStore(Archive(tmp_path,"owner",jobs_enabled=True))
    assert store.archive.read(legacy["run_id"])["conclusion"]=="historic"
    with pytest.raises(ValueError): submit(store,"legacy")
    job=submit(store,"queued")
    manual=Archive(tmp_path,"owner")
    assert manual.read(legacy["run_id"])["conclusion"]=="historic"
    with pytest.raises(ValueError): manual.reserve("queued","scope","queued","stub",False)
    first=store.claim("one")
    reopened=Archive(tmp_path,"owner")
    assert reopened.read(first["run_id"])["status"]=="accepted"
    assert not reopened.cancel(first["run_id"])
    with pytest.raises(ValueError): reopened.reserve("new","scope","new","stub",False)
    outsider=JobStore(Archive(tmp_path,"other",jobs_enabled=True))
    with pytest.raises(KeyError): outsider.get(job["job_id"])
    assert outsider.list()==[]


def test_legacy_active_blocks_claim_and_timeout_releases_slot(tmp_path):
    old=Archive(tmp_path,"owner")
    legacy,_=old.reserve("old","scope","previous","stub",False)
    store=JobStore(Archive(tmp_path,"owner",jobs_enabled=True),clock=Clock())
    a=submit(store,"a"); b=submit(store,"b")
    assert store.claim("worker") is None
    assert old.transition(legacy["run_id"],"interrupted")
    claim=store.claim("worker")
    assert store.may_dispatch(claim["job_id"],claim["token"])
    assert store.finish(claim["job_id"],claim["token"],"timed_out")
    assert store.get(a["job_id"])["status"]=="timed_out"
    assert not store.bound_archive(claim["job_id"],claim["token"]).transition(claim["run_id"],"completed")
    assert store.claim("worker")["job_id"]==b["job_id"]


def test_malformed_database_refused(tmp_path):
    archive=Archive(tmp_path,"owner")
    with archive.connect() as db:
        db.execute("CREATE TABLE thinker_jobs(a)")
        db.execute("CREATE TABLE thinker_job_attempts(b)")
    with pytest.raises(ValueError): JobStore(Archive(tmp_path,"owner",jobs_enabled=True))
