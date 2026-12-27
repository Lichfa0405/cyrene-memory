"""Opt-in persistent thinker scheduling; no model-based scheduling decisions."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import math
import re
import sqlite3
from datetime import datetime, timezone
from uuid import uuid4

from .archive import ArchiveIntegrityError
from .job_store import JobStore
from .privacy import sanitize_payload

LOG = logging.getLogger(__name__)
_ID = re.compile(r"[a-f0-9]{32}")


class _Busy(ValueError):
    """Transient lock conflict. Never replay a user's operation."""


def _is_busy(exc):
    code = getattr(exc, "sqlite_errorcode", None)
    return (isinstance(exc, sqlite3.OperationalError) and isinstance(code, int)
            and (code & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))


_MAX_BUSY_POLLS = 8


def settings(raw):
    """Fail closed for malformed scheduling configuration."""
    if not isinstance(raw, dict) or raw.get("enabled") is not True:
        raise ValueError("后台作业未启用")
    defaults = {"concurrency": 1, "queue_limit": 32, "lease_seconds": 15,
                "poll_seconds": 0.25}
    if set(raw) - {"enabled", "plans", *defaults}:
        raise ValueError("后台作业配置无效")
    config = {key: raw.get(key, default) for key, default in defaults.items()}
    for key, low, high in (("concurrency", 1, 4), ("queue_limit", 1, 128)):
        if type(config[key]) is not int or not low <= config[key] <= high:
            raise ValueError("后台作业配置无效")
    for key, low, high in (("lease_seconds", 0.3, 120), ("poll_seconds", 0.01, 5)):
        value = config[key]
        if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
            raise ValueError("后台作业配置无效")
    if config["poll_seconds"] > config["lease_seconds"] / 3:
        raise ValueError("心跳间隔超过租约安全范围")
    return config


class Scheduler:
    """Owns only jobs; never acquires the ordinary chat or bridge lock.

    SQLite claims arbitrate across instances. A lost lease means uncertain
    execution, not permission to redispatch. The runner's archive and model
    transport have independent durable fencing. A model request already
    handed to a provider cannot be reliably recalled; late output is ignored.
    """

    def __init__(self, thinker, config):
        plans = config.get("plans", {}) if isinstance(config, dict) else {}
        config = settings(config)
        self.thinker = thinker
        self.concurrency = config["concurrency"]
        self.queue_limit = config["queue_limit"]
        self.lease_seconds = config["lease_seconds"]
        self.poll_seconds = config["poll_seconds"]
        self.store = JobStore(thinker.archive, queue_limit=self.queue_limit)
        self.worker_id = uuid4().hex
        self.closed = False
        self.healthy = True
        self.error = ""
        self.task = None
        self.active = {}
        self.wake = asyncio.Event()
        from .plans import Planner
        self.planner = Planner.configure(self, plans)
        self.store.plans_enabled = self.planner is not None

    def start(self):
        """Starts autonomously in host loop; repeated calls do not spawn workers."""
        if self.closed or not self.healthy or self.task is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self.task = loop.create_task(self._loop(), context=contextvars.Context())
        if self.planner:
            self.planner.start(loop)

    def _halt(self):
        if self.healthy:
            LOG.error("后台作业数据库不可用，停止派发")
        self.healthy = False
        self.error = "database_unavailable"
        for _, signal, _ in self.active.values():
            signal.set()
        self.wake.set()

    async def _db(self, operation, *args, **kwargs):
        try:
            return await asyncio.to_thread(operation, *args, **kwargs)
        except ArchiveIntegrityError:
            self._halt()
            raise
        except (KeyError, ValueError):
            # Bad request, missing job, or changed attempt are expected and
            # must not halt the dispatcher. DB methods must propagate SQLite
            # and unexpected integrity errors rather than disguise them.
            raise
        except Exception as exc:
            if _is_busy(exc):
                raise _Busy("后台作业数据库暂忙，请稍后查询状态") from None
            self._halt()
            raise ValueError("后台作业数据库不可用") from None

    @staticmethod
    def _job_id(value):
        if not isinstance(value, str) or not _ID.fullmatch(value):
            raise ValueError("作业编号无效")
        return value

    @staticmethod
    def _page(params):
        try:
            page = int(params.get("page", 1))
        except (ValueError, TypeError):
            raise ValueError("页码无效") from None
        if not 1 <= page <= 1000000:
            raise ValueError("页码无效")
        return page

    def _publish_recovery(self):
        # New BUSY errors still re-latch in _loop. Only a complete poll
        # resets the consecutive failure counter. Never clear a fatal error.
        if self.healthy and not self.closed and self.error == "database_busy":
            self.error = ""

    async def _poll(self):
        await self._db(self.store.reconcile)
        for job_id, (claim, signal, task) in list(self.active.items()):
            if task.done():
                # Keep unexpected runner errors from disappearing.
                await asyncio.gather(task, return_exceptions=True)
                del self.active[job_id]
                continue
            if not await self._db(self.store.heartbeat, job_id, claim["token"],
                                  self.lease_seconds):
                # Includes cancellation, expired or superseded lease.
                signal.set()
        # All active leases and cancellation signals have been checked.
        # These workers must not wait for an unrelated (possibly empty)
        # claim. With no workers, keep BUSY until claim or poll succeeds.
        if self.active:
            self._publish_recovery()
        while not self.closed and self.healthy and len(self.active) < self.concurrency:
            claim = await self._db(self.store.claim, self.worker_id,
                                   self.concurrency, self.lease_seconds)
            if claim is None:
                break
            if self.closed or not self.healthy:
                # A close can race the blocking database claim; do not
                # create a model worker after shutdown was requested.
                await self._db(self.store.finish, claim["job_id"], claim["token"],
                               "interrupted")
                break
            self._publish_recovery()
            signal = asyncio.Event()
            task = asyncio.create_task(self._execute(claim, signal), context=contextvars.Context())
            self.active[claim["job_id"]] = claim, signal, task

    async def _loop(self):
        busy_polls = 0
        try:
            while not self.closed and self.healthy:
                self.wake.clear()
                try:
                    # Restart at reconciliation, never resume a stale claim.
                    await self._poll()
                except _Busy:
                    # Another request may have halted us while _poll awaited SQLite.
                    if self.closed or not self.healthy:
                        return
                    busy_polls += 1
                    self.error = "database_busy"
                    if busy_polls >= _MAX_BUSY_POLLS:
                        self._halt()
                        return
                    if busy_polls == 1:
                        LOG.warning("后台作业数据库暂忙，暂停领取并等待恢复")
                    await asyncio.sleep(min(0.05 * 2 ** (busy_polls - 1), 0.5))
                    continue
                if busy_polls and self.healthy:
                    LOG.info("后台作业数据库恢复，已重新核对租约")
                    busy_polls = 0
                    self._publish_recovery()
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=self.poll_seconds)
                except TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception:
            self._halt()

    @staticmethod
    def _harvest(task):
        """Consume a deliberately detached transitory runner's exception."""
        try:
            task.exception()
        except (asyncio.CancelledError, Exception):
            pass

    async def _execute(self, claim, signal):
        job_id, token = claim["job_id"], claim["token"]
        task = asyncio.create_task(self.thinker.execute_job(claim, self.store, signal))
        fallback = "review"
        # _run owns the normal whole-job deadline. A bounded drain grace
        # handles a pathological provider that ignores its request timeout.
        timeout = float(claim["timeout"])
        grace = min(2.0, self.lease_seconds / 3)
        try:
            done, _ = await asyncio.wait({task}, timeout=timeout + grace)
            if task not in done:
                signal.set()
                task.cancel()
                task.add_done_callback(self._harvest)
                fallback = "timed_out"
            else:
                # A returned runner need not be considered success. The
                # store finds its associated *durably terminal* archive;
                # absent that, the result is uncertain and needs review.
                await task
        except asyncio.CancelledError:
            signal.set()
            task.cancel()
            task.add_done_callback(self._harvest)
            raise
        except Exception as exc:
            # JobStoreUnavailable wraps the SQLite error at the dispatch
            # marker or archive fence. Never retry a runner or a model call.
            from . import JobStoreUnavailable
            if not (_is_busy(exc) or (isinstance(exc, JobStoreUnavailable)
                                      and _is_busy(exc.__context__))):
                self._halt()
            # No automatic retry; in particular a lost transport response
            # is not evidence that the provider never received a request.
            LOG.warning("后台思考未返回完整结果，等待审查")
        finally:
            try:
                await self._db(self.store.finish, job_id, token, fallback)
            except _Busy:
                # Durable archive or lease expiry determines the outcome.
                LOG.warning("后台作业结算遇锁，等待档案与租约核对")
            except Exception:
                self._halt()
            self.wake.set()

    async def request(self, method, name, params, data):
        if self.closed:
            raise KeyError(name)
        self.start()
        if name in ("schedules", "schedule_create", "schedule_control"):
            if self.planner:
                return await self.planner.request(method, name, data)
            if method == "GET" and name == "schedules":
                return {"enabled": False}
            raise KeyError(name)
        if method == "GET":
            if name == "job_status":
                counts = {}
                try:
                    counts = await self._db(self.store.stats)
                except _Busy:
                    raise
                except Exception:
                    self._halt()
                return {"enabled": True,
                        "scheduler": {"running": self.task is not None and not self.task.done()
                                      and self.healthy and not self.closed,
                                      "healthy": self.healthy, "error": self.error},
                        "concurrency": self.concurrency, "queue_limit": self.queue_limit,
                        "counts": counts}
            if name == "jobs":
                page = self._page(params)
                jobs = await self._db(self.store.list, limit=100, page=page)
                counts = await self._db(self.store.stats)
                # A concurrent transition between list and stats can change
                # page boundaries; the next read obtains a fresh snapshot.
                total = sum(counts.values())
                return {"jobs": jobs, "page": page, "has_more": total > page * 100}
            if name == "job_detail":
                return await self._detail(self._job_id(params.get("job_id")))
        if method != "POST" or name not in (
                "job_submit", "job_cancel", "job_expedite", "job_resume"):
            raise KeyError(name)
        if not isinstance(data, dict):
            raise ValueError("参数类型不正确")
        if name == "job_submit":
            priority = data.get("priority", 0)
            if type(priority) is not int or priority not in (0, 1):
                raise ValueError("作业优先级无效")
            return await self._submit({key: value for key, value in data.items()
                                       if key != "priority"}, priority)
        expected = {"job_id", "expected_attempt", "confirmed"} if name == "job_resume" else {"job_id"}
        if set(data) != expected:
            raise ValueError("作业操作参数无效")
        job_id = self._job_id(data["job_id"])
        if name != "job_cancel" and not self.healthy:
            raise ValueError("后台作业已停止派发")
        if name == "job_cancel":
            job = await self._db(self.store.cancel, job_id)
            worker = self.active.get(job_id)
            if worker is not None:
                worker[1].set()
        elif name == "job_expedite":
            job = await self._db(self.store.expedite, job_id)
        else:
            if (type(data["expected_attempt"]) is not int or data["expected_attempt"] < 1
                    or data["confirmed"] is not True):
                raise ValueError("请确认中断作业的具体执行尝试")
            job = await self._db(self.store.retry, job_id, data["expected_attempt"], True)
        self.wake.set()
        return job

    async def _submit(self, data, priority=0, *, probe=False):
        if self.closed:
            raise KeyError("job_submit")
        self.start()
        if not self.healthy:
            raise ValueError("后台作业已停止派发")
        prepared = self.thinker.prepare_job(data, probe=probe)
        job = await self._db(self.store.submit, prepared["request_id"], prepared,
                             prepared["fingerprint"], prepared["timeout"], priority=priority,
                             source="panel", job_type="probe" if probe else "think")
        self.wake.set()
        return job

    async def _detail(self, job_id):
        job = await self._db(self.store.get, job_id)
        result = None
        if job.get("run_id"):
            try:
                result = await self._db(self.thinker.archive.read, job["run_id"])
            except KeyError:
                # It may have been cancelled before the first claim.
                pass
        return sanitize_payload({**job, "result": result})

    async def legacy_state(self):
        current = await self.request("GET", "job_status", {}, None)
        counts = current["counts"]
        busy = any(counts.get(key, 0) for key in ("queued", "running", "cancelling"))
        # Legacy path is single-submit UI; stable job IDs make cancel work
        # after a page reload, even if another scheduler claimed the work.
        active_id = next(iter(self.active), None)
        if busy and active_id is None:
            jobs = await self._db(self.store.list, limit=100, page=1)
            active = next((job for job in jobs if job["status"] in ("running", "queued", "cancelling")), None)
            active_id = active["job_id"] if active else None
        return {"busy": busy, "active_run_id": active_id}

    async def legacy_submit(self, data, probe=False):
        job = await self._submit(data, probe=probe)
        return {"run_id": job["job_id"], "status": self._legacy_status(job["status"])}

    @staticmethod
    def _legacy_status(status):
        # Review is not an automatic retry. Old clients already understand
        # interrupted, and queued appears as accepted until a worker claims.
        return {"queued": "accepted", "review": "interrupted",
                "cancelling": "cancelled"}.get(status, status)

    async def legacy_result(self, run_id):
        run_id = self._job_id(run_id)
        try:
            job = await self._detail(run_id)
        except KeyError:
            return await self._db(self.thinker.archive.read, run_id)
        result = job.pop("result") or {}
        created = job.get("created_at")
        if isinstance(created, (int, float)):
            created = datetime.fromtimestamp(created, timezone.utc).isoformat()
        return sanitize_payload({
            **result, "run_id": run_id, "status": self._legacy_status(job["status"]),
            "scope_id": job.get("scope_id"), "question": job.get("question"),
            "model": job.get("model"), "created_at": result.get("created_at") or created,
            "job_id": run_id, "job_status": job["status"],
        })

    async def legacy_cancel(self, run_id):
        run_id = self._job_id(run_id)
        try:
            job = await self.request("POST", "job_cancel", {}, {"job_id": run_id})
        except KeyError:
            # An old history panel may hold an attempt run ID rather than
            # the stable job ID. Map only the current attempt. A stale
            # historical attempt cannot cancel a new paid execution.
            try:
                owner_job = await self._db(self.store.get_by_run_id, run_id)
            except KeyError:
                # The archive itself also rejects generic writes to bound
                # job runs, protecting the historical/stale ID fallback.
                await self._db(self.thinker.archive.cancel, run_id)
                result = await self._db(self.thinker.archive.read, run_id)
                return {"run_id": run_id, "status": result["status"]}
            if owner_job.get("run_id") != run_id:
                raise ValueError("历史执行尝试不可取消当前作业")
            job = await self._db(self.store.cancel, owner_job["job_id"],
                                 expected_attempt=owner_job["attempt_no"], expected_run_id=run_id)
            worker = self.active.get(owner_job["job_id"])
            if worker is not None and worker[0]["attempt_no"] == owner_job["attempt_no"]:
                worker[1].set()
            self.wake.set()
        return {"run_id": run_id, "status": self._legacy_status(job["status"])}

    async def close(self):
        self.closed = True
        self.wake.set()
        if self.planner:
            await self.planner.close()
        # Do not claim anything after shutdown. Keep queued rows intact.
        if self.task is not None:
            await asyncio.gather(self.task, return_exceptions=True)
        workers = list(self.active.values())
        for _, signal, _ in workers:
            signal.set()
        # A polite shutdown does not equate to user cancellation; the
        # fence/reconciliation retains uncertainty for an in-flight request.
        tasks = [task for _, _, task in workers]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=min(2.0, self.lease_seconds / 3))
            for task in pending:
                task.cancel()
                task.add_done_callback(self._harvest)
            # Each _execute finally persists review or reconciles the already
            # committed result. No job is put back in the queue automatically.
            if pending:
                await asyncio.wait(pending, timeout=1.0)
        self.active.clear()
