"""Durable bounded wake-ups. Publish slot and job in one archive transaction."""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import sqlite3
from contextlib import contextmanager
from uuid import uuid4

from .job_store import _dump
from .privacy import sanitize_payload, sanitize_text
from .wake_evidence import fingerprint

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS thinker_plans(
    plan_id TEXT PRIMARY KEY, owner TEXT NOT NULL, key TEXT NOT NULL, digest TEXT NOT NULL,
    body TEXT NOT NULL, grant TEXT NOT NULL, kind TEXT NOT NULL, reason TEXT NOT NULL,
    status TEXT NOT NULL, due_at INTEGER NOT NULL, interval_seconds INTEGER NOT NULL,
    remaining INTEGER NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
    last_job_id TEXT, last_digest TEXT, parent_job_id TEXT, UNIQUE(owner,key))""",
    "CREATE INDEX IF NOT EXISTS thinker_due ON thinker_plans(owner,status,due_at)",
    """CREATE TABLE IF NOT EXISTS thinker_wakes(
    owner TEXT NOT NULL, plan_id TEXT NOT NULL, due_at INTEGER NOT NULL,
    action TEXT NOT NULL, at REAL NOT NULL, job_id TEXT UNIQUE, checked INTEGER NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS thinker_pending ON thinker_wakes(owner,checked)",
)
_FIELDS = {"kind", "reason", "due_at", "interval_seconds", "max_runs"}
_ACTION = {"pause": ("active", "paused"), "resume": ("paused", "active"),
           "approve": ("proposed", "active"), "reject": ("proposed", "rejected")}


class Planner:
    @classmethod
    def configure(cls, scheduler, raw):
        if (not isinstance(raw, dict) or set(raw) - {"enabled", "proposals_enabled"}
                or any(type(x) is not bool for x in raw.values())):
            raise ValueError("唤醒配置无效")
        return cls(scheduler, raw.get("proposals_enabled", False)) if raw.get("enabled") else None

    def __init__(self, scheduler, proposals):
        self.scheduler, self.store = scheduler, scheduler.store
        self.owner, self.thinker = self.store.owner, scheduler.thinker
        self.proposals_enabled = proposals
        self.task = None
        self.stop = asyncio.Event()
        self._scan_offset = 0
        self.error = ""
        with self.connection(write=True) as db:
            for sql in _SCHEMA:
                db.execute(sql)

    @contextmanager
    def connection(self, *, write=False):
        with self.store.archive.connect() as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def _log(self, db, row, action, job_id=None, *, at=None):
        db.execute("""INSERT INTO thinker_wakes(owner,plan_id,due_at,action,at,job_id,checked)
                      VALUES(?,?,?,?,?,?,?)""", (self.owner, row["plan_id"], row["due_at"],
                    action, self.store.clock() if at is None else at, job_id,
                    int(job_id is None or not self.proposals_enabled)))

    def _row(self, db, key):
        row = db.execute("SELECT * FROM thinker_plans WHERE owner=? AND plan_id=?",
                         (self.owner, key)).fetchone()
        if not row:
            raise KeyError("plan_id")
        return row

    @staticmethod
    def _public(row):
        body = json.loads(row["body"])
        fields = ("plan_id", "kind", "reason", "status", "due_at", "interval_seconds",
                  "remaining", "last_job_id", "parent_job_id")
        return sanitize_payload({**{k: row[k] for k in fields}, "question": body["question"],
                                 "scope_id": body["scope_id"], "filters": body.get("filters", {})})

    def listing(self):
        with self.connection() as db:
            plans = db.execute("""SELECT * FROM thinker_plans WHERE owner=?
                ORDER BY (status IN ('active','paused') OR (status='proposed' AND due_at>?))
                DESC,rowid DESC LIMIT 150""",
                               (self.owner, self.store.clock()))
            history = db.execute("""SELECT w.plan_id,w.due_at,w.action,w.at,w.job_id,j.status
                FROM thinker_wakes w LEFT JOIN thinker_jobs j ON j.owner=w.owner AND j.job_id=w.job_id
                WHERE w.owner=? ORDER BY w.rowid DESC LIMIT 100""", (self.owner,))
            return {"enabled": True, "proposals_enabled": self.proposals_enabled, "error": self.error,
                    "plans": [self._public(row) for row in plans],
                    "history": [dict(row) for row in history]}

    def create(self, data):
        if not _FIELDS <= data.keys():
            raise ValueError("唤醒计划缺少参数")
        with self.connection(write=True) as db:
            return self._public(self._create(db, data))

    def _occupied(self, db, now):
        # Retain expired suggestions for audit, but release their slots.
        return db.execute("""SELECT count(*) FROM thinker_plans WHERE owner=?
            AND (status IN ('active','paused') OR (status='proposed' AND due_at>?))""",
            (self.owner, now)).fetchone()[0]

    def _create(self, db, data, parent=None):
        due, interval, count = (data[k] for k in ("due_at", "interval_seconds", "max_runs"))
        kind, reason = data["kind"], data["reason"]
        if (any(type(v) is not int for v in (due, interval, count)) or not 1 <= count <= 100
                or not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 300
                or kind not in ("once", "interval", "nightly")
                or (kind == "once" and (count != 1 or interval != 0))
                or (kind == "nightly" and interval != 86400)
                or (kind == "interval" and not 60 <= interval <= 2592000)):
            raise ValueError("唤醒时间、次数或原因无效")
        body = {k: v for k, v in data.items() if k not in _FIELDS}
        job = self.thinker.prepare_job(body)
        body.update(question=job["question"], system_prompt=job["prompt"])
        key = "model:" + parent if parent else "user:" + job["request_id"]
        digest = self.thinker._digest(data)
        prior = db.execute("SELECT * FROM thinker_plans WHERE owner=? AND key=?",
                           (self.owner, key)).fetchone()
        if prior:
            if prior["digest"] != digest:
                raise ValueError("请求编号已对应其他计划")
            return prior
        now = self.store.clock()
        if not now < due <= now + 366 * 86400:
            raise ValueError("请指定未来一年内的时间")
        if self._occupied(db, now) >= 100:
            raise ValueError("计划已达上限")
        plan_id = uuid4().hex
        db.execute("""INSERT INTO thinker_plans(plan_id,owner,key,digest,body,grant,kind,reason,
            status,due_at,interval_seconds,remaining,parent_job_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (plan_id, self.owner, key, digest, _dump(body), job["fingerprint"], kind,
             sanitize_text(reason.strip()), "proposed" if parent else "active", due, interval, count, parent))
        row = self._row(db, plan_id)
        self._log(db, row, "proposed" if parent else "created")
        return row

    def control(self, data):
        if set(data) != {"plan_id", "action"} or not all(isinstance(x, str) for x in data.values()):
            raise ValueError("计划操作无效")
        with self.connection(write=True) as db:
            row = self._row(db, data["plan_id"])
            action = data["action"]
            if action == "cancel" and row["status"] in ("active", "paused"):
                status = "cancelled"
            elif action in _ACTION and row["status"] == _ACTION[action][0]:
                status = _ACTION[action][1]
            else:
                raise ValueError("计划状态已变化")
            # Snapshot after acquiring the write lock. A live offer already
            # occupies its slot. Expiry, capacity and audit must agree even
            # when the wall clock crosses due_at during the transaction.
            now = self.store.clock()
            if action == "approve":
                if not self.proposals_enabled or row["due_at"] <= now:
                    raise ValueError("建议过期或未启用")
                if self._occupied(db, now) > 100:
                    raise ValueError("计划已达上限")
            if status == "active":
                self._prepare(row)
            if action == "resume" and row["last_job_id"] and row["interval_seconds"]:
                previous = self.store._row(db, row["last_job_id"])
                if previous["status"] == "cancelled" and previous["attempt_no"] == 0:
                    # Only a never-claimed cancellation can be acknowledged here.
                    # Retain the original job link in thinker_wakes for audit.
                    due, step = row["due_at"], row["interval_seconds"]
                    due += max(0, (int(now) - due) // step + 1) * step
                    db.execute("""UPDATE thinker_plans SET last_job_id=NULL,due_at=?
                                  WHERE owner=? AND plan_id=?""", (due, self.owner, row["plan_id"]))
                    row = self._row(db, row["plan_id"])
            db.execute("UPDATE thinker_plans SET status=?,revision=revision+1 WHERE plan_id=?",
                       (status, row["plan_id"]))
            self._log(db, row, {"approve": "approved", "reject": "rejected", "resume": "resumed",
                                "pause": "paused", "cancel": "cancelled"}[action], at=now)
            return self._public(self._row(db, row["plan_id"]))

    def _prepare(self, row):
        prepared = self.thinker.prepare_job(json.loads(row["body"]))
        if prepared["fingerprint"] != row["grant"]:
            raise ValueError("原授权或配置已变更")
        return prepared

    def _advance(self, db, row, action, job_id=None, digest=None):
        # Coalesce missed intervals to one check and keep the original phase.
        interval = row["interval_seconds"]
        now = int(self.store.clock())
        due = row["due_at"]
        if interval:
            due += interval * (1 + max(0, now - due) // interval)
        paused = action in ("blocked", "evidence_error")
        left = row["remaining"] - int(not paused)
        state = "paused" if paused else ("active" if left else "completed")
        self._log(db, row, action, job_id)
        db.execute("""UPDATE thinker_plans SET status=?,due_at=?,remaining=?,revision=revision+1,
            last_job_id=coalesce(?,last_job_id),last_digest=? WHERE plan_id=?""",
            (state, row["due_at"] if paused else due, left, job_id, digest, row["plan_id"]))

    def _due(self, row, *, scan_only=False):
        # Never hold the archive lock over business database reads.
        outcome, digest = "", None
        try:
            payload = self._prepare(row)
        except ValueError:
            outcome = "blocked"
        if not outcome and row["kind"] == "nightly":
            try:
                digest = fingerprint(self.thinker, payload)
            except (ValueError, OSError, sqlite3.Error, KeyError):
                outcome = "evidence_error"
        with self.connection(write=True) as db:
            current = self._row(db, row["plan_id"])
            if (current["revision"] != row["revision"] or current["status"] != "active"
                    or current["due_at"] > self.store.clock() or self.scheduler.closed
                    or not self.scheduler.healthy or self.scheduler.error):
                return
            processed = None
            if not outcome and row["last_job_id"]:
                prior = self.store._row(db, row["last_job_id"])
                if prior["status"] in ("running", "queued", "cancelling"):
                    outcome = "skipped_active"
                elif prior["status"] not in ("completed", "insufficient"):
                    outcome = "blocked"
                elif row["kind"] == "nightly":
                    # A queued snapshot is not proof the model ever saw it.
                    record = db.execute("""SELECT details FROM thinker_runs
                        WHERE owner=? AND run_id=? AND status=?""",
                        (self.owner, prior["run_id"], prior["status"])).fetchone()
                    if record:
                        processed = json.loads(record["details"]).get("initial_evidence_digest")
            if not outcome and row["kind"] == "nightly":
                if digest is None:
                    outcome = "empty"
                elif digest == processed:
                    outcome = "unchanged"
            if outcome:
                self._advance(db, row, outcome, digest=processed)
                return
            if scan_only or self.store._queued_count(db) >= self.store.queue_limit:
                return
            request = "wake_" + uuid4().hex
            # Keep the exact verified grant. Only the unique execution ID
            # and its derived fingerprint differ from the approved template.
            payload["request_id"] = request
            del payload["fingerprint"]
            payload["fingerprint"] = self.thinker._digest(payload)
            job = self.store._insert(db, request, payload["fingerprint"], _dump(payload),
                                     payload["timeout"], "schedule", "think", 0)
            self._advance(db, row, "queued", job["job_id"], processed)

    def _propose(self):
        # Only terminal, cited scheduled results can offer a pending suggestion.
        with self.connection() as db:
            pending = db.execute("""SELECT w.job_id FROM thinker_wakes w JOIN thinker_jobs j
                ON j.job_id=w.job_id AND j.owner=w.owner WHERE w.owner=? AND w.checked=0
                AND j.status IN ('completed','insufficient','cancelled','failed','timed_out')
                LIMIT 16""", (self.owner,)).fetchall()
        for item in pending:
            with self.connection(write=True) as db:
                row = db.execute("""SELECT w.plan_id,j.status,j.completed_at,r.details,w.job_id
                  FROM thinker_wakes w JOIN thinker_jobs j ON j.job_id=w.job_id AND j.owner=w.owner
                  LEFT JOIN thinker_runs r ON r.run_id=j.run_id AND r.owner=w.owner
                  WHERE w.owner=? AND w.job_id=? AND w.checked=0""", (self.owner,item[0])).fetchone()
                if not row:
                    continue
                db.execute("UPDATE thinker_wakes SET checked=1 WHERE job_id=?", (row["job_id"],))
                details = json.loads(row["details"] or "{}")
                suggestion = details.get("followup")
                if not (row["status"] == "completed" and details.get("final_refs") and suggestion):
                    continue
                plan = self._row(db, row["plan_id"])
                if plan["parent_job_id"] or plan["status"] not in ("active", "completed"):
                    continue
                try:
                    self._prepare(plan)
                    self._create(db, {**json.loads(plan["body"]), "request_id": uuid4().hex,
                        "kind": "once", "max_runs": 1, "interval_seconds": 0,
                        "due_at": int(row["completed_at"]) + suggestion["delay_seconds"],
                        "reason": suggestion["reason"], "question": suggestion["question"]},
                        parent=row["job_id"])
                except ValueError:
                    self._log(db, plan, "blocked")

    def tick(self):
        if self.scheduler.closed or not self.scheduler.healthy or self.scheduler.error:
            return
        if self.proposals_enabled:
            self._propose()
        with self.connection() as db:
            # Rotate only while saturated. As soon as capacity returns,
            # restart at the oldest due slot, preserving normal queue order.
            full = self.store._queued_count(db) >= self.store.queue_limit
            if not full:
                self._scan_offset = 0
            rows = db.execute("""SELECT * FROM thinker_plans WHERE owner=? AND status='active'
                AND due_at<=? ORDER BY due_at,rowid LIMIT 16 OFFSET ?""",
                (self.owner, self.store.clock(), self._scan_offset)).fetchall()
            self._scan_offset = self._scan_offset + 16 if full and len(rows) == 16 else 0
        for row in rows:
            self._due(row, scan_only=full)

    async def request(self, method, name, data):
        scheduler = self.scheduler
        if method == "GET" and name == "schedules":
            return await scheduler._db(self.listing)
        if method != "POST" or not isinstance(data, dict):
            raise KeyError(name)
        if not scheduler.healthy or self.error:
            raise ValueError("计划扫描已停止")
        if name == "schedule_create":
            return await scheduler._db(self.create, data)
        if name == "schedule_control":
            return await scheduler._db(self.control, data)
        raise KeyError(name)

    def start(self, loop):
        self.task = loop.create_task(self._loop(), context=contextvars.Context())

    async def _loop(self):
        from .jobs import _is_busy
        while not self.scheduler.closed and self.scheduler.healthy:
            try:
                await asyncio.to_thread(self.tick)
            except Exception as exc:
                if not _is_busy(exc):
                    self.error = "scan_failed"
                    logging.getLogger(__name__).error("唤醒扫描已停止，请核对档案和配置")
                    self.scheduler._halt()
                    return
            try:
                await asyncio.wait_for(self.stop.wait(), 1)
            except TimeoutError:
                pass

    async def close(self):
        self.stop.set()
        if self.task:
            await asyncio.gather(self.task, return_exceptions=True)
