"""Private one-host run history. No connection to the business database."""

import json
import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from uuid import uuid4

from .privacy import sanitize_payload, sanitize_text

_ACTIVE = ("accepted", "running")
_TERMINAL = {"completed", "insufficient", "failed", "timed_out", "interrupted", "cancelled"}


class ArchiveIntegrityError(ValueError):
    """The archive or a companion file failed an identity check."""


class Archive:
    def __init__(self, directory, owner, *, jobs_enabled=False, persistent=False):
        self.owner = owner
        self.path = directory / "thinker.db"
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        self.identity = self._check()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            names = {row[0] for row in existing}
            allowed = {"thinker_runs", "thinker_jobs", "thinker_job_attempts"}
            plans = {"thinker_plans", "thinker_wakes"}
            if names & plans:
                allowed |= plans
            if names - allowed or (names & (allowed - {"thinker_runs"}) and names != allowed):
                raise ValueError("非思考档案库")
            db.execute("""
                CREATE TABLE IF NOT EXISTS thinker_runs(
                    run_id TEXT PRIMARY KEY, owner TEXT NOT NULL,
                    request_id TEXT NOT NULL, scope_id TEXT NOT NULL,
                    question TEXT NOT NULL, model TEXT NOT NULL,
                    created_at TEXT NOT NULL, status TEXT NOT NULL,
                    details TEXT NOT NULL DEFAULT '{}',
                    UNIQUE(owner,request_id))
            """)
            # The terminal compare-and-set and the final-answer state must agree,
            # including after a process dies during synthesis. Keep the last
            # durable retrieval stop reason/evidence and never claim a fresh
            # evaluation of transient in-flight work after restart.
            # Scheduled attempts have their own explicit lease recovery. Never
            # interrupt them merely because another Archive instance opened.
            exclusion = (" AND NOT EXISTS (SELECT 1 FROM thinker_job_attempts a"
                         " WHERE a.run_id=thinker_runs.run_id)" if "thinker_job_attempts" in names else "")
            if not (jobs_enabled or persistent):
                db.execute("""UPDATE thinker_runs SET status='interrupted',
                                  details=json_patch(details,?)
                              WHERE owner=? AND status IN ('running','accepted')""" + exclusion,
                           (json.dumps({"final_answer_status": "interrupted"}), owner))

    def _check(self):
        info = self.path.lstat()
        if info.st_nlink != 1 or not stat.S_ISREG(info.st_mode):
            raise ArchiveIntegrityError("档案必须是独立普通文件")
        for suffix in ("-journal", "-wal", "-shm"):
            side = self.path.with_name(self.path.name + suffix)
            try:
                side_info = side.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(side_info.st_mode) and side_info.st_nlink == 0:
                # SQLite can unlink a rollback journal during lstat: the
                # lookup found its inode, but the link count is already zero.
                # Recheck the sidecar path once, never trust that stale inode.
                # A replacement must still pass the original strict checks.
                try:
                    side_info = side.lstat()
                except FileNotFoundError:
                    continue
            if not stat.S_ISREG(side_info.st_mode) or side_info.st_nlink != 1:
                raise ArchiveIntegrityError("档案辅助文件无效")
        return info.st_dev, info.st_ino

    @contextmanager
    def connect(self):
        if self._check() != self.identity:
            raise ArchiveIntegrityError("档案文件发生变化")
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw",
                                     uri=True, timeout=0.5)) as db, db:
            yield db

    def reserve(self, request_id, scope_id, question, model, busy, fingerprint=""):
        question = sanitize_text(question)
        # These values are identity keys, not free text. Reject rather than
        # redact to avoid conflating distinct request IDs or scopes.
        if sanitize_text(request_id) != request_id or sanitize_text(scope_id) != scope_id:
            raise ValueError("invalid archive identity")
        model = sanitize_text(model)
        with self.connect() as db:
            # Serializes reserve/idempotency across threads and processes.
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT run_id,status,scope_id,question,details FROM thinker_runs
                              WHERE owner=? AND request_id=?""",
                             (self.owner, request_id)).fetchone()
            if row:
                if ((row[2], sanitize_text(row[3])) != (scope_id, question)
                        or json.loads(row[4]).get("prompt_hash", "") != fingerprint):
                    raise ValueError("请求编号已被其他参数使用")
                return {"run_id": row[0], "status": row[1]}, False
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='thinker_jobs'").fetchone():
                if db.execute("SELECT 1 FROM thinker_jobs WHERE owner=? AND request_id=?",
                              (self.owner, request_id)).fetchone():
                    raise ValueError("request_id belongs to a background job")
                if db.execute("SELECT 1 FROM thinker_jobs WHERE status IN ('running','cancelling')").fetchone():
                    raise ValueError("background job already executing")
            if busy:
                raise ValueError("已有思考在执行，请稍后再试")
            run_id = uuid4().hex
            db.execute("""INSERT INTO thinker_runs
                       (run_id,owner,request_id,scope_id,question,model,created_at,status,details)
                       VALUES(?,?,?,?,?,?,?,'accepted',?)""",
                       (run_id, self.owner, request_id, scope_id, question, model,
                        datetime.now(timezone.utc).isoformat(), json.dumps({
                            "prompt_hash": fingerprint,
                            "final_synthesis_entered": False,
                            "final_answer_status": "not_entered",
                            "final_refs": [],
                            "model_calls": 0,
                        })))
            return {"run_id": run_id, "status": "accepted"}, True

    def transition(self, run_id, status, **details):
        if status not in {"running", *_TERMINAL}:
            raise ValueError("invalid archive status")
        # Status and final-answer status are committed in one CAS. An old
        # caller need not supply the new field, and a late worker cannot
        # publish a different result or replace the stopped retrieval trace.
        if status in _TERMINAL:
            details["final_answer_status"] = status
        if "attempts" in details and "model_calls" not in details:
            details["model_calls"] = len(details["attempts"])
        if "sources" in details and "final_refs" not in details:
            details["final_refs"] = [row["ref"] for row in details["sources"]]
        safe_details = sanitize_payload(details)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            exclusion = ""
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='thinker_job_attempts'").fetchone():
                exclusion = (" AND NOT EXISTS (SELECT 1 FROM thinker_job_attempts a"
                             " WHERE a.run_id=thinker_runs.run_id)")
            return db.execute("""UPDATE thinker_runs SET status=?,details=json_patch(details,?)
                WHERE owner=? AND run_id=? AND status IN ('accepted','running')""" + exclusion,
                (status, json.dumps(safe_details, ensure_ascii=False), self.owner, run_id)
            ).rowcount == 1

    def cancel(self, run_id, **details):
        """Atomically end an active run. Late results cannot overwrite it."""
        return self.transition(run_id, "cancelled", **details)

    def terminal(self, run_id):
        """Unknown or another owner's run is never eligible for further work."""
        with self.connect() as db:
            row = db.execute("SELECT status FROM thinker_runs WHERE owner=? AND run_id=?",
                             (self.owner, run_id)).fetchone()
            return row is None or row[0] not in _ACTIVE

    def read(self, run_id=None, page=1):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            columns = "run_id,scope_id,question,model,created_at,status"
            if run_id is None:
                rows = db.execute(f"""SELECT {columns} FROM thinker_runs WHERE owner=?
                    ORDER BY rowid DESC LIMIT 21 OFFSET ?""",
                    (self.owner, (page - 1) * 20)).fetchall()
                return {"runs": [sanitize_payload(dict(r)) for r in rows[:20]],
                        "page": page, "has_more": len(rows) > 20}
            row = db.execute(f"SELECT {columns},details FROM thinker_runs WHERE owner=? AND run_id=?",
                             (self.owner, run_id)).fetchone()
            if not row:
                raise KeyError("run_id")
            result = dict(row)
            details = json.loads(result.pop("details"))
            # Pre-Fix02 records remain readable. Unknown observations stay
            # unknown; a missing historical synthesis flag is not evidence
            # that synthesis did not occur. Reconstruct only count and refs
            # that were actually persisted in old receipts.
            log = details.get("retrieval_log")
            first = (log[0].get("added") if isinstance(log, list) and log
                     and isinstance(log[0], dict) and log[0].get("round") == 0 else None)
            attempts = details.get("attempts")
            sources = details.get("sources")
            return sanitize_payload({"usage": None, "sources": [], "elapsed_ms": None,
                    "reason": "", "conclusion": "", "unknown": "", "error": "",
                    "retrieval_log": [], "actual_scope": None, "evidence": [],
                    "conflicts": [], "advice": [],
                    "initial_evidence_count": first,
                    "retrieval_stop_reason": None,
                    "final_synthesis_entered": None,
                    "final_answer_status": (result["status"] if result["status"] in _TERMINAL else None),
                    "model_calls": len(attempts) if isinstance(attempts, list) else None,
                    "final_refs": [r["ref"] for r in sources
                                   if isinstance(r, dict) and isinstance(r.get("ref"), str)]
                                  if isinstance(sources, list) else [],
                    **details, **result})
