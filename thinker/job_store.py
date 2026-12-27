"""Persistent owner-scoped jobs. All writes target the separate thinker archive.

Claims and attempt fencing are SQLite transactions; no model call occurs here.
A durable may-dispatch marker deliberately precedes transport, so process loss
cannot distinguish a sent request from the small pre-send crash window.
"""
from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
import time
from datetime import datetime, timezone
from uuid import uuid4

from .privacy import sanitize_payload, sanitize_text
from .memory_access import validate_scope
from .archive import _TERMINAL

LOG = logging.getLogger(__name__)

_JOB_END = frozenset(_TERMINAL) | {"review"}
_ACTIVE = ("running", "cancelling")
_ID = re.compile(r"[A-Za-z0-9_-]{1,80}\Z")
_JOB_ID = re.compile(r"[a-f0-9]{32}\Z")
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS thinker_jobs(
        job_id TEXT PRIMARY KEY, owner TEXT NOT NULL, request_id TEXT NOT NULL,
        fingerprint TEXT NOT NULL, payload TEXT NOT NULL, source TEXT NOT NULL,
        job_type TEXT NOT NULL, priority INTEGER NOT NULL, status TEXT NOT NULL,
        created_at REAL NOT NULL, started_at REAL, completed_at REAL,
        timeout REAL NOT NULL, attempt_no INTEGER NOT NULL DEFAULT 0,
        run_id TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0,
        recovery_reason TEXT NOT NULL DEFAULT '', UNIQUE(owner,request_id))""",
    """CREATE TABLE IF NOT EXISTS thinker_job_attempts(
        job_id TEXT NOT NULL, attempt_no INTEGER NOT NULL, run_id TEXT NOT NULL UNIQUE,
        worker TEXT NOT NULL, token TEXT NOT NULL UNIQUE, status TEXT NOT NULL,
        started_at REAL NOT NULL, completed_at REAL, lease_until REAL NOT NULL,
        heartbeat_at REAL NOT NULL, may_dispatch INTEGER NOT NULL DEFAULT 0,
        concurrency INTEGER NOT NULL, recovery_reason TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(job_id,attempt_no))""",
    """CREATE INDEX IF NOT EXISTS thinker_jobs_claim
        ON thinker_jobs(owner,status,priority DESC,created_at)""",
)
_JOB_COLS = {"job_id","owner","request_id","fingerprint","payload","source","job_type",
             "priority","status","created_at","started_at","completed_at","timeout","attempt_no",
             "run_id","cancel_requested","recovery_reason"}
_ATTEMPT_COLS = {"job_id","attempt_no","run_id","worker","token","status","started_at",
                 "completed_at","lease_until","heartbeat_at","may_dispatch","concurrency","recovery_reason"}


def _dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _bounded(number, low, high):
    return type(number) in (float, int) and math.isfinite(number) and low <= number <= high


class JobStore:
    def __init__(self, archive, queue_limit=32, *, clock=time.time):
        if type(queue_limit) is not int or not 1 <= queue_limit <= 1000:
            raise ValueError("invalid queue limit")
        self.plans_enabled = False
        self.reflection_enabled = False
        self.reflection_authority = None
        self.archive, self.owner, self.queue_limit, self.clock = archive, archive.owner, queue_limit, clock
        with archive.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA[:2]:
                db.execute(statement)
            for tab, cols in (("thinker_jobs", _JOB_COLS), ("thinker_job_attempts", _ATTEMPT_COLS)):
                if {row[1] for row in db.execute("PRAGMA table_info("+tab+")")} != cols:
                    raise ValueError("invalid job store schema")
            # Check unique constraints needed by atomic idempotence and fencing.
            for tab, expected in (("thinker_jobs", {("job_id",),("owner","request_id")}),
                                  ("thinker_job_attempts", {("job_id","attempt_no"),("run_id",),("token",)})):
                actual = set()
                for row in db.execute("PRAGMA index_list("+tab+")"):
                    if row[2] and not row[4]:
                        # SQLite's index names are database-controlled, not model input.
                        quoted = '"' + row[1].replace('"', '""') + '"'
                        actual.add(tuple(r[2] for r in db.execute("PRAGMA index_info("+quoted+")")))
                if not expected <= actual:
                    raise ValueError("invalid job store keys")
            db.execute(_SCHEMA[2])

    def _row(self, db, job_id):
        row = db.execute("SELECT * FROM thinker_jobs WHERE owner=? AND job_id=?",
                         (self.owner, job_id)).fetchone()
        if row is None:
            raise KeyError("job_id")
        return row

    def _public(self, db, row):
        data = dict(row)
        payload = json.loads(data.pop("payload"))
        data.pop("owner")
        data.pop("fingerprint")
        data.update(question=payload.get("question"), scope_id=payload.get("scope_id"),
                    model=payload.get("model"))
        attempts = [dict(r) for r in db.execute(
            """SELECT attempt_no,run_id,status,started_at,completed_at,heartbeat_at,
                      lease_until,may_dispatch,recovery_reason FROM thinker_job_attempts
               WHERE job_id=? ORDER BY attempt_no""", (data["job_id"],))]
        data["attempts"] = attempts
        data["cancel_requested"] = bool(data["cancel_requested"])
        # Expose usage from associated archive, not untrusted queued payload.
        if data["run_id"]:
            record = db.execute("SELECT details FROM thinker_runs WHERE owner=? AND run_id=?",
                                (self.owner, data["run_id"])).fetchone()
            if record:
                details = json.loads(record[0])
                for field in ("usage", "estimated_cost_total", "estimated_costs",
                              "elapsed_ms", "model_calls", "error_code", "error"):
                    if field in details:
                        data[field] = details[field]
        return sanitize_payload(data)

    def _queued_count(self, db):
        # Disabled plans are parked, never consume manual queue capacity.
        return db.execute("""SELECT count(*) FROM thinker_jobs WHERE owner=? AND status='queued'
                             AND (source='panel' OR (source='schedule' AND ?) OR (source='reflection' AND ?))""",
                          (self.owner, self.plans_enabled, self.reflection_enabled)).fetchone()[0]

    def submit(self, request_id, payload, fingerprint, timeout, priority=0,
               source="panel", job_type="think"):
        if not isinstance(request_id, str) or not _ID.fullmatch(request_id) or sanitize_text(request_id) != request_id:
            raise ValueError("invalid request_id")
        if not isinstance(fingerprint, str) or not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
            raise ValueError("invalid fingerprint")
        if not isinstance(payload, dict) or not {"question","scope_id","model","prompt","selected_scope"} <= set(payload):
            raise ValueError("invalid job payload")
        if not all(isinstance(payload[k], str) for k in ("question","scope_id","model","prompt")):
            raise ValueError("invalid job payload")
        if not _bounded(timeout, .001, 120) or type(priority) is not int or priority not in (0, 1):
            raise ValueError("invalid job limits")
        if source != "panel" or job_type not in ("think", "probe"):
            raise ValueError("unsupported job source/type")
        scope = payload["selected_scope"]
        if scope is None:
            if job_type != "probe":
                raise ValueError("missing selected scope")
        else:
            validate_scope(scope)
        safe = sanitize_payload(payload)
        for field in ("selected_scope","scope_id","model"):
            if safe[field] != payload[field]:
                raise ValueError("invalid authorization identity")
        encoded = _dump(safe)
        with self.archive.connect() as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            return self._insert(db, request_id, fingerprint, encoded, timeout, source, job_type, priority)

    def submit_reflection(self, payload):
        """First reserve raw sources in Memory, then persist the queued job.

        No SQLite transaction spans a model call. The two local databases
        are not an atomic distributed transaction: a crash between the claim
        and the job INSERT keeps the Memory reservation, never frees it or
        writes any fact. The same explicit request may recover a pre-send
        claim while its lease is live; uncertain/expired work is HOLD.
        """
        authority = self.reflection_authority
        if not self.reflection_enabled or authority is None:
            raise ValueError("反思已关闭")
        descriptor = payload["reflection"]
        if descriptor.get("version") != 2:
            raise ValueError("旧反思作业未绑定原料")
        if authority.get_mode(self.owner) != ("thinker_review", descriptor["mode_epoch"]):
            raise ValueError("反思模式已变化")
        encoded = _dump(payload)
        with self.archive.connect() as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT 1 FROM thinker_jobs WHERE owner=? AND request_id=?",
                               (self.owner, payload["request_id"])).fetchone()
            if prior:
                # Existing identical job is a receipt lookup, not a second
                # material claim or a new execution of a completed request.
                return self._insert(db, payload["request_id"], payload["fingerprint"],
                                    encoded, payload["timeout"], "reflection", "reflect", 0)
            conflict = db.execute("""SELECT 1 FROM thinker_jobs j,
                json_each(j.payload, '$.reflection.refs') refs
                WHERE j.owner=? AND j.source='reflection' AND j.request_id<>?
                AND refs.value IN (SELECT value FROM json_each(?)) LIMIT 1""",
                (self.owner, payload["request_id"], _dump(descriptor["refs"]))).fetchone()
            if conflict:
                raise ValueError("材料已归入其他反思批次")
            if self._queued_count(db) >= self.queue_limit:
                raise ValueError("queue full")
            claim = authority.claim(self.owner, "thinker_review", descriptor["mode_epoch"],
                                    payload["request_id"], descriptor["raw_ids"],
                                    event_ids=[int(ref.split(":")[1]) for ref in descriptor["refs"]],
                                    expected_manifest=descriptor["manifest"], ttl=600)
            if claim["manifest"] != descriptor["manifest"] or claim["raw_ids"] != descriptor["raw_ids"]:
                raise ValueError("反思原料领取不一致")
            # Token and raw material text stay in the Memory authority, not
            # in the job payload, public status, archive or model request.
            return self._insert(db, payload["request_id"], payload["fingerprint"],
                                encoded, payload["timeout"], "reflection", "reflect", 0)

    def _insert(self, db, request_id, fingerprint, encoded, timeout, source, job_type, priority):
        """Caller owns an IMMEDIATE transaction and supplies a validated frozen job."""
        prior = db.execute("SELECT * FROM thinker_jobs WHERE owner=? AND request_id=?",
                           (self.owner,request_id)).fetchone()
        if prior:
            if (prior["fingerprint"], prior["payload"], prior["timeout"], prior["source"], prior["job_type"]) != (
                    fingerprint,encoded,timeout,source,job_type):
                raise ValueError("request_id already bound to another input")
            return self._public(db,prior)
        if db.execute("SELECT 1 FROM thinker_runs WHERE owner=? AND request_id=?",
                      (self.owner,request_id)).fetchone():
            raise ValueError("request_id belongs to an earlier manual run")
        if self._queued_count(db) >= self.queue_limit:
            raise ValueError("queue full")
        key = uuid4().hex
        db.execute("""INSERT INTO thinker_jobs(job_id,owner,request_id,fingerprint,payload,
                     source,job_type,priority,status,created_at,timeout) VALUES(?,?,?,?,?,?,?,?,'queued',?,?)""",
                   (key,self.owner,request_id,fingerprint,encoded,source,job_type,priority,self.clock(),timeout))
        return self._public(db,self._row(db,key))

    def _attempt(self, db, job_id, token):
        return db.execute("""SELECT a.*,j.status AS job_status,j.cancel_requested
                             FROM thinker_job_attempts a JOIN thinker_jobs j
                               ON a.job_id=j.job_id AND a.attempt_no=j.attempt_no
                             WHERE j.owner=? AND j.job_id=? AND a.token=?""",
                          (self.owner,job_id,token)).fetchone()

    def _valid(self, row, now, *, cancelling=False):
        return (row is not None and row["lease_until"] > now and row["status"] == "running"
                and (row["job_status"] == "running" or cancelling and row["job_status"] == "cancelling"))

    def _archive_end(self, db, run_id, status, reason):
        # Preserve evidence/usage; never rewrite an already terminal archive.
        db.execute("""UPDATE thinker_runs SET status=?,details=json_patch(details,?)
                      WHERE owner=? AND run_id=? AND status IN ('accepted','running')""",
                   (status,_dump({"final_answer_status":status,"error_code":reason,
                                  "error":"作业中断或结束，未自动重新派发"}),self.owner,run_id))

    def _end(self, db, row, status, reason, now):
        key, num, run = row["job_id"], row["attempt_no"], row["run_id"]
        db.execute("""UPDATE thinker_jobs SET status=?,completed_at=?,recovery_reason=?
                      WHERE owner=? AND job_id=? AND attempt_no=?""",
                   (status,now,reason,self.owner,key,num))
        db.execute("""UPDATE thinker_job_attempts SET status=?,completed_at=?,recovery_reason=?
                      WHERE job_id=? AND attempt_no=?""", (status,now,reason,key,num))
        if run:
            self._archive_end(db,run,"interrupted" if status=="review" else status,reason)

    def _archive_status(self,db,run):
        row = db.execute("SELECT status FROM thinker_runs WHERE owner=? AND run_id=?",
                         (self.owner,run)).fetchone()
        if row is None:
            raise ValueError("associated archive missing")
        return row[0]

    def _hold_reflection(self, row, reason):
        if row["source"] != "reflection" or self.reflection_authority is None:
            return
        try:
            claim = self.reflection_authority.get_claim(self.owner, row["request_id"])
            self.reflection_authority.hold(claim, reason)
        except ValueError:
            # Already stale, terminal or from a pre-02 archive. Never release
            # a reservation just to make the thinker queue finish.
            return
        except (OSError, sqlite3.Error):
            LOG.warning("反思原料状态待独立核对；未释放原料占用")

    def _reconcile(self, db, now):
        rows = db.execute("""SELECT j.*,a.lease_until,a.may_dispatch FROM thinker_jobs j
                            JOIN thinker_job_attempts a ON a.job_id=j.job_id AND a.attempt_no=j.attempt_no
                            WHERE j.owner=? AND j.status IN ('running','cancelling')""", (self.owner,)).fetchall()
        count = 0
        for row in rows:
            arch = self._archive_status(db,row["run_id"])
            expired = row["lease_until"] <= now
            # Successful terminal archive is authoritative even if worker died
            # between archiving and synchronizing job status. Other terminal
            # statuses may precede the draining of a slow in-flight transport.
            if row["status"]=="cancelling":
                if not expired:
                    continue
                status, reason = "cancelled","cancelled_after_lease_expiry"
            elif arch in ("completed","insufficient") or expired and arch in _TERMINAL:
                status, reason = arch,"reconciled_archive"
            elif expired:
                status, reason = ("review","dispatch_result_unknown") if row["may_dispatch"] else ("interrupted","lease_expired_before_dispatch")
            else:
                continue
            self._end(db,row,status,reason,now)
            if status not in ("completed", "insufficient"):
                self._hold_reflection(row, "job_reconciled")
            count += 1
        return count

    def reconcile(self):
        with self.archive.connect() as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            return self._reconcile(db,self.clock())

    def claim(self, worker, concurrency=1, lease_seconds=10):
        if not isinstance(worker,str) or not _ID.fullmatch(worker) or sanitize_text(worker)!=worker:
            raise ValueError("invalid worker")
        if type(concurrency) is not int or not 1 <= concurrency <= 32 or not _bounded(lease_seconds,.01,600):
            raise ValueError("invalid lease")
        with self.archive.connect() as db:
            db.row_factory=sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            now=self.clock()
            self._reconcile(db,now)
            # Manual and background dispatches cannot acquire independent pools.
            # Mode switches must occur at a quiescent host boundary.
            if db.execute("""SELECT 1 FROM thinker_runs r WHERE status IN ('accepted','running')
                       AND NOT EXISTS (SELECT 1 FROM thinker_job_attempts a WHERE a.run_id=r.run_id) LIMIT 1""").fetchone():
                return None
            active=db.execute("""SELECT a.concurrency FROM thinker_job_attempts a JOIN thinker_jobs j
                    ON j.job_id=a.job_id AND j.attempt_no=a.attempt_no
                    WHERE j.status IN ('running','cancelling') AND a.lease_until>?""",(now,)).fetchall()
            if len(active)>=min([concurrency]+[r[0] for r in active]):
                return None
            row=db.execute("""SELECT * FROM thinker_jobs WHERE owner=? AND status='queued'
                              AND (source='panel' OR (source='schedule' AND ?) OR (source='reflection' AND ?))
                              ORDER BY priority DESC,created_at,rowid LIMIT 1""",(self.owner,self.plans_enabled, self.reflection_enabled)).fetchone()
            if row is None:
                return None
            key,num,run,token=row["job_id"],row["attempt_no"]+1,uuid4().hex,uuid4().hex
            payload=json.loads(row["payload"])
            # Internal request namespace is not accepted by the manual API.
            db.execute("""INSERT INTO thinker_runs(run_id,owner,request_id,scope_id,question,model,
                         created_at,status,details) VALUES(?,?,?,?,?,?,?,'accepted',?)""",
                       (run,self.owner,f"@job-{key}-{num}",payload["scope_id"],payload["question"],
                        payload["model"],datetime.fromtimestamp(now,timezone.utc).isoformat(),_dump({"prompt_hash": row["fingerprint"],
                        "final_synthesis_entered":False,"final_answer_status":"not_entered","final_refs":[],"model_calls":0})))
            db.execute("""INSERT INTO thinker_job_attempts(job_id,attempt_no,run_id,worker,token,status,
                     started_at,lease_until,heartbeat_at,concurrency) VALUES(?,?,?,?,?,'running',?,?,?,?)""",
                       (key,num,run,worker,token,now,now+lease_seconds,now,concurrency))
            db.execute("""UPDATE thinker_jobs SET status='running',attempt_no=?,run_id=?,started_at=?,completed_at=NULL
                          WHERE owner=? AND job_id=? AND status='queued'""",(num,run,now,self.owner,key))
            return {**self._public(db,self._row(db,key)), "token":token,"payload":payload}

    def heartbeat(self, job_id, token, lease_seconds=10):
        if not _bounded(lease_seconds,.01,600):
            raise ValueError("invalid lease")
        with self.archive.connect() as db:
            db.row_factory=sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            now=self.clock()
            row=self._attempt(db,job_id,token)
            if not self._valid(row,now):
                return False
            return db.execute("UPDATE thinker_job_attempts SET heartbeat_at=?,lease_until=? WHERE token=?",
                              (now, now+lease_seconds,token)).rowcount==1

    def may_dispatch(self,job_id,token):
        with self.archive.connect() as db:
            db.row_factory=sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            row=self._attempt(db,job_id,token)
            if not self._valid(row,self.clock()) or self._archive_status(db,row["run_id"]) not in ("accepted","running"):
                return False
            return db.execute("UPDATE thinker_job_attempts SET may_dispatch=may_dispatch+1 WHERE token=?",
                              (token,)).rowcount==1

    def dispatch_deadline(self, job_id, token):
        """Fresh post-marker snapshot, including cancellations by a peer.

        No new dispatch marker and no transaction held over network I/O.
        """
        with self.archive.connect() as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            row = self._attempt(db, job_id, token)
            if (not self._valid(row, self.clock()) or row["cancel_requested"]
                    or not row["may_dispatch"]
                    or self._archive_status(db, row["run_id"]) not in ("accepted", "running")):
                return None
            return row["lease_until"]

    def finish(self,job_id,token,status,**details):
        if status not in _JOB_END:
            raise ValueError("invalid final job status")
        with self.archive.connect() as db:
            db.row_factory=sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            now=self.clock()
            attempt=self._attempt(db,job_id,token)
            if not self._valid(attempt,now,cancelling=True):
                return False
            row=self._row(db,job_id)
            archived=self._archive_status(db,row["run_id"])
            if row["status"]=="cancelling":
                status,reason="cancelled","cancelled"
            elif archived in _TERMINAL:
                status,reason=archived,"archived_result"
            elif status == "timed_out":
                reason = "timeout_dispatch_unknown" if attempt["may_dispatch"] else "timeout_before_dispatch"
            elif status == "failed" and not attempt["may_dispatch"]:
                reason = "failed_before_dispatch"
            else:
                # Never report successful completion on a missing receipt.
                # In-flight request may be billed; retry only by explicit approval.
                if attempt["may_dispatch"]:
                    status,reason="review","dispatch_result_unknown"
                else:
                    status,reason="interrupted","ended_without_archive"
            self._end(db,row,status,reason,now)
            return True

    def cancel(self,job_id,*,expected_attempt=None,expected_run_id=None):
        with self.archive.connect() as db:
            db.row_factory=sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            now=self.clock()
            self._reconcile(db,now)
            row=self._row(db,job_id)
            # A legacy API only knows an attempt run ID. Never let its
            # stale read cancel a newly confirmed execution of the same job.
            if ((expected_attempt is not None and row["attempt_no"]!=expected_attempt)
                    or (expected_run_id is not None and row["run_id"]!=expected_run_id)):
                raise ValueError("job attempt changed")
            if row["status"] in ("queued","interrupted","review"):
                db.execute("UPDATE thinker_jobs SET cancel_requested=1 WHERE owner=? AND job_id=?",
                           (self.owner,job_id))
                # Keep prior attempts' states intact when cancelling after review.
                db.execute("""UPDATE thinker_jobs SET status='cancelled',completed_at=?,recovery_reason='cancelled'
                           WHERE owner=? AND job_id=?""",(now,self.owner,job_id))
            elif row["status"]=="running":
                db.execute("""UPDATE thinker_jobs SET status='cancelling',cancel_requested=1
                              WHERE owner=? AND job_id=?""",(self.owner,job_id))
                self._archive_end(db,row["run_id"],"cancelled","cancelled")
            result = self._public(db,self._row(db,job_id))
        if result["status"] in ("cancelled", "cancelling"):
            self._hold_reflection(row, "job_cancelled")
        return result

    def retry(self,job_id,expected_attempt,confirmed):
        if confirmed is not True or type(expected_attempt) is not int:
            raise ValueError("explicit confirmation and attempt required")
        with self.archive.connect() as db:
            db.row_factory=sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            self._reconcile(db,self.clock())
            row=self._row(db,job_id)
            if row["source"] == "reflection":
                raise ValueError("反思原料需独立核对，禁止重新派发原作业")
            if row["source"] == "schedule" and not self.plans_enabled:
                raise ValueError("计划未启用")
            if row["status"] not in ("review","interrupted") or row["attempt_no"]!=expected_attempt:
                raise ValueError("job cannot be retried")
            if self._queued_count(db)>=self.queue_limit:
                raise ValueError("queue full")
            db.execute("""UPDATE thinker_jobs SET status='queued',run_id=NULL,started_at=NULL,
                     completed_at=NULL,recovery_reason='human_confirmed_retry',cancel_requested=0
                     WHERE owner=? AND job_id=?""",(self.owner,job_id))
            return self._public(db,self._row(db,job_id))

    resume=retry

    def expedite(self,job_id):
        with self.archive.connect() as db:
            db.row_factory=sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            row=self._row(db,job_id)
            if row["status"]!="queued":
                raise ValueError("only queued jobs can be expedited")
            db.execute("UPDATE thinker_jobs SET priority=1 WHERE owner=? AND job_id=?",(self.owner,job_id))
            return self._public(db,self._row(db,job_id))

    def get(self,job_id):
        with self.archive.connect() as db:
            db.row_factory=sqlite3.Row
            db.execute("BEGIN")
            return self._public(db,self._row(db,job_id))

    read=get

    def get_by_run_id(self,run_id):
        with self.archive.connect() as db:
            db.row_factory=sqlite3.Row
            db.execute("BEGIN")
            row=db.execute("SELECT * FROM thinker_jobs WHERE owner=? AND run_id=?",
                           (self.owner,run_id)).fetchone()
            if row is None:
                raise KeyError("run_id")
            return self._public(db,row)

    def list(self,limit=100,page=1):
        if type(limit) is not int or not 1<=limit<=1000 or type(page) is not int or not 1<=page<=1000000:
            raise ValueError("invalid page")
        with self.archive.connect() as db:
            db.row_factory=sqlite3.Row
            db.execute("BEGIN")
            rows=db.execute("""SELECT * FROM thinker_jobs WHERE owner=? ORDER BY
                          CASE WHEN status IN ('running','cancelling') THEN 0 WHEN status='queued' THEN 1 ELSE 2 END,
                          CASE WHEN status='queued' THEN priority END DESC,
                          CASE WHEN status='queued' THEN created_at END,
                          CASE WHEN status!='queued' THEN created_at END DESC,rowid
                          LIMIT ? OFFSET ?""",(self.owner,limit,(page-1)*limit)).fetchall()
            return [self._public(db,r) for r in rows]

    def stats(self):
        with self.archive.connect() as db:
            return dict(db.execute("SELECT status,count(*) FROM thinker_jobs WHERE owner=? GROUP BY status",
                                   (self.owner,)).fetchall())

    def bound_archive(self,job_id,token):
        return _BoundArchive(self,job_id,token)


class _BoundArchive:
    """Only the claimed current attempt can update its own archive row."""
    def __init__(self,store,job_id,token):
        self.store,self.job_id,self.token=store,job_id,token

    def transition(self,run_id,status,**details):
        if status not in {"running",*_TERMINAL}:
            raise ValueError("invalid archive status")
        if status in _TERMINAL:
            details["final_answer_status"]=status
        if "attempts" in details and "model_calls" not in details:
            details["model_calls"]=len(details["attempts"])
        if "sources" in details and "final_refs" not in details:
            details["final_refs"]=[r["ref"] for r in details["sources"]]
        with self.store.archive.connect() as db:
            db.row_factory=sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            row=self.store._attempt(db,self.job_id,self.token)
            if not self.store._valid(row,self.store.clock()) or row["run_id"]!=run_id:
                return False
            return db.execute("""UPDATE thinker_runs SET status=?,details=json_patch(details,?)
                  WHERE owner=? AND run_id=? AND status IN ('accepted','running')""",
                  (status,_dump(sanitize_payload(details)),self.store.owner,run_id)).rowcount==1

    def cancel(self,run_id,**details):
        return self.transition(run_id,"cancelled",**details)

    def read(self,run_id):
        with self.store.archive.connect() as db:
            db.row_factory=sqlite3.Row
            row=self.store._attempt(db,self.job_id,self.token)
            if row is None or row["run_id"]!=run_id:
                raise KeyError("run_id")
        return self.store.archive.read(run_id)

    def terminal(self,run_id):
        with self.store.archive.connect() as db:
            db.row_factory=sqlite3.Row
            row=self.store._attempt(db,self.job_id,self.token)
            if not self.store._valid(row,self.store.clock()) or row["run_id"]!=run_id:
                return True
        return self.store.archive.terminal(run_id)
