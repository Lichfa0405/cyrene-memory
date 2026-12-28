"""Manual and scheduled thinking. Plans are managed on the authenticated local dashboard."""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import re
import sqlite3
import time
from copy import copy, deepcopy

from . import evidence, inference, memory_access, reflection, reflection_input, retrieval
from .archive import Archive
from .privacy import sanitize_payload, sanitize_text
from .response import FOLLOWUP_INSTRUCTIONS

LOG = logging.getLogger(__name__)


class JobStoreUnavailable(RuntimeError):
    """The job controller must stop dispatching on a durable store failure."""

_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")


def _legacy(scope):
    return set(scope) == {"event_ids", "task_ids", "since", "until"}


def build(directory, owner, settings, models, *, factory=None, reflection_authority=None):
    """Fail closed without affecting the existing chat host."""
    if not isinstance(settings, dict) or settings.get("enabled") is not True:
        return None
    try:
        clients, rates = inference.clients(settings, models, factory)
        prompt = inference.validate_prompt(settings.get("system_prompt", ""))
        scopes = settings["scopes"]
        timeout = settings.get("timeout_seconds", 30)
        budget = retrieval.limits(settings.get("retrieval", {}))
        if not isinstance(scopes, dict) or not scopes or len(scopes) > 32:
            raise ValueError
        for name, scope in scopes.items():
            if not _ID.fullmatch(name):
                raise ValueError
            memory_access.validate_scope(scope)
        if type(timeout) not in (float, int) or not 0 < timeout <= 120:
            raise ValueError
        scheduling = settings.get("scheduler", {})
        if not isinstance(scheduling, dict) or type(scheduling.get("enabled", False)) is not bool:
            raise ValueError("调度配置无效")
        enabled = scheduling.get("enabled", False)
        thinker = Thinker(directory, owner, clients, deepcopy(scopes), timeout, rates, prompt, budget,
                          jobs_enabled=enabled, reflection_authority=reflection_authority)
        if enabled:
            from .jobs import Scheduler
            thinker.reflection_batches = reflection_input.configure(
                settings.get("reflection", {}), thinker.scopes)
            thinker.scheduler = Scheduler(thinker, scheduling)
            thinker.scheduler.store.reflection_authority = reflection_authority
            thinker.scheduler.store.reflection_enabled = bool(thinker.reflection_batches and reflection_authority)
        return thinker
    except Exception:
        LOG.warning("思考模块配置或档案不可用，保持关闭")
        return None


class Thinker:
    def __init__(self, directory, owner, clients, scopes, timeout, rates, prompt, budget, *,
                 archive=None, jobs_enabled=False, before_dispatch=None, reflection_authority=None):
        self.owner = owner
        self.clients = clients
        self.model = clients[0][1]
        self.rates = rates
        self.prompt = sanitize_text(prompt)
        self.scopes = scopes
        self.timeout = timeout
        self.budget = budget
        self.archive = (archive if archive is not None else
                        Archive(directory, owner, jobs_enabled=True) if jobs_enabled else
                        Archive(directory, owner))
        self.scheduler = None
        self.before_dispatch = before_dispatch
        self.dispatch_blocked = None
        self.reflection_batches = {}
        self.reflection_authority = reflection_authority
        self.reflection_payload = None
        self.scheduled = False
        self.allow_followup = False
        self._memory = None  # Optional trusted host binding, never a request field.
        self.source = directory / "cyrene_memory.db"
        self.guard = asyncio.Lock()
        self.active = None
        self.job_id = None
        self.cancel_signal = None
        self.active_attempts = []
        self.active_logical_calls = 0
        self.active_retrieval_details = None
        self.job_started = None
        self.closed = False

    @property
    def busy(self):
        return self.active is not None and not self.active.done()

    def start(self):
        """Host lifecycle entry, independent of dashboard page visits."""
        if self.scheduler is not None:
            self.scheduler.start()

    def _job_binding(self):
        # A digest of approved runtime settings only: do not persist tokens or
        # endpoint strings. Configuration changes fail closed instead of silently
        # dispatching stored jobs to a different model/endpoint/budget.
        material = {
            "models": [[alias, model.model, getattr(model, "endpoint", ""),
                        getattr(model, "request_timeout", None)] for alias, model in self.clients],
            "rates": self.rates, "budget": self.budget, "timeout": self.timeout,
        }
        if self._memory is not None:
            material["memory"] = self._memory.identity
        return self._digest(material)

    def _reader(self, scope):
        return retrieval.Retrieval(self.source, self.owner, scope, self.budget,
                                   binding=self._memory)

    def _snapshot(self, scope):
        if self._memory is None:
            return evidence.snapshot(self.source, self.owner, scope)
        return self._memory.open(self.owner, scope).snapshot()

    @staticmethod
    def _digest(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                         separators=(",", ":"), allow_nan=False).encode()).hexdigest()

    def prepare_job(self, data, probe=False):
        """Validate and freeze a dashboard-approved question and authority.

        No arbitrary executable, file path, owner or scope ID grant is accepted.
        The queued job is revalidated against the current trusted configuration
        before execution; immutable authorization fields must match exactly.
        """
        key, scope, question, prompt, selected = self._parse_submission(data, probe)
        filters = deepcopy(data.get("filters", {}))
        if sanitize_payload(filters) != filters or sanitize_payload(selected) != selected:
            raise ValueError("作业授权范围含不可持久化字段")
        if sanitize_text(key) != key or sanitize_text(scope) != scope:
            raise ValueError("作业编号或范围无效")
        binding = self._job_binding()
        payload = {
            "request_id": key, "question": question, "scope_id": scope,
            "model": self.model.model, "prompt": prompt, "selected_scope": selected,
            "scope_hash": self._digest(selected), "binding_hash": binding,
            "timeout": self.timeout, "budget": deepcopy(self.budget),
            "filters": filters, "filters_supplied": "filters" in data, "probe": probe,
        }
        # Fingerprint includes exact selected grant, content, controls. Retain
        # request-id semantics for durable duplicate suppression.
        fingerprint = self._digest(payload)
        payload["fingerprint"] = fingerprint
        if sanitize_payload(payload) != payload:
            raise ValueError("作业字段不可安全持久化")
        return payload

    async def execute_job(self, claim, store, cancelled):
        """Run one leased attempt using existing R2 parsing/retrieval pipeline.

        Every mutable per-run field lives in a private Thinker child. There is
        no new Archive constructor/recovery sweep for a worker, and archived
        transitions use the store's transactional lease fence.
        """
        key, token = claim["job_id"], claim["token"]
        run_id = claim["run_id"]
        bound = store.bound_archive(key, token)
        payload = claim["payload"]
        reflecting = claim.get("source") == "reflection"
        material_claim = None

        # A committed marker records a possible charge, not lasting permission.
        # Recheck after each marker (including fallback), off the event loop.
        lease_until = None

        def dispatch_marker(_alias):
            nonlocal lease_until
            if reflecting:
                reflection.verify(self, payload, material_claim)
            try:
                if not store.may_dispatch(key, token):
                    return False
                lease_until = store.dispatch_deadline(key, token)
            except Exception:
                raise JobStoreUnavailable("作业派发记录不可用") from None
            if lease_until is None:
                return False
            if reflecting:
                # Memory's durable send marker is separate from the job
                # marker. Either denied/uncertain marker forbids another send.
                self.reflection_authority.mark_dispatched(material_claim)
                self.reflection_authority.check(material_claim)
                lease_until = store.dispatch_deadline(key, token)
                if lease_until is None:
                    return False
                lease_until = min(lease_until, material_claim["expires_at"])
            return True

        try:
            if type(payload["probe"]) is not bool or type(payload["filters_supplied"]) is not bool:
                raise ValueError
            body = {"request_id": payload["request_id"]}
            if not payload["probe"]:
                body.update(question=payload["question"], scope_id=payload["scope_id"],
                            system_prompt=payload["prompt"])
                if payload["filters_supplied"]:
                    body["filters"] = payload["filters"]
            if reflecting:
                if (claim.get("job_type") != "reflect" or not store.reflection_enabled
                        or self.reflection_authority is None
                        or payload.get("reflection", {}).get("version") != 2):
                    raise ValueError
                material_claim = await asyncio.to_thread(
                    self.reflection_authority.get_claim, self.owner, payload["request_id"])
                current, rows = await asyncio.to_thread(reflection.verify, self, payload, material_claim)
            else:
                current = self.prepare_job(body, probe=payload["probe"])
            if current != payload or claim["timeout"] != current["timeout"]:
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError):
            # Configuration drift, an invalid stored job, or revoked authority
            # may not cause a model call. Preserve an actionable static category.
            if material_claim is not None:
                try:
                    await asyncio.to_thread(self.reflection_authority.hold, material_claim, "authority_changed")
                except (ValueError, OSError, sqlite3.Error):
                    pass  # Already fenced by expiry/mode; no release or retry.
            await asyncio.to_thread(bound.transition, run_id, "failed",
                                    error_code="job_authority_changed",
                                    error="作业授权范围或执行配置已变化，请重新提交")
            return
        worker = Thinker(self.source.parent, self.owner,
                         [(alias, copy(model)) for alias, model in self.clients],
                         deepcopy(self.scopes), current["timeout"], deepcopy(self.rates),
                         current["prompt"], deepcopy(current["budget"]),
                         archive=bound, before_dispatch=dispatch_marker)
        worker._memory = self._memory

        def dispatch_blocked():
            # Called on the event loop immediately before transport. A poll
            # that cannot confirm ownership must not authorize a new send.
            scheduler = self.scheduler
            if (lease_until is None or store.clock() >= lease_until
                    or (scheduler is not None and (scheduler.closed
                        or not scheduler.healthy or scheduler.error))):
                cancelled.set()
                return True
            return False

        # Only the server-authored job source carries this capability.
        # A client-supplied request ID or system prompt never enables it.
        planner = getattr(self.scheduler, "planner", None)
        worker.scheduled = claim.get("source") == "schedule"
        worker.allow_followup = (worker.scheduled
                                 and getattr(planner, "proposals_enabled", False) is True)
        if reflecting:
            worker.clients = worker.clients[:1]
            worker.reflection_payload = payload
            worker.reflection_rows = rows
            worker.recheck_reflection = lambda: reflection.verify(self, payload, material_claim)
            worker.reflection_receipt = False

            def finalize_reflection(answer):
                # An archive job ending is never proof of raw consumption.
                # Check current host grants, both durable leases, and the
                # exact linked raw material at the candidate receipt boundary.
                reflection.verify(self, payload, material_claim)
                if store.dispatch_deadline(key, token) is None or cancelled.is_set():
                    raise ValueError("反思作业已结束")
                proposal = answer["reflection"]
                disposition = ("hold" if proposal["review_status"] == "hold"
                               and proposal["outcome"] == "proposed" else proposal["outcome"])
                self.reflection_authority.finish_review(
                    material_claim, result_digest=proposal["proposal_hash"], status=disposition)

            worker.finalize_reflection = finalize_reflection
        worker.dispatch_blocked = dispatch_blocked
        worker.job_id = run_id
        worker.job_started = time.monotonic()
        worker.cancel_signal = cancelled
        deadline = worker.job_started + worker.timeout

        def job_send_guard():
            # Opt-in adapters invoke this synchronously in the transport thread.
            # Never set asyncio signals here or repeat a charge/dispatch marker.
            if cancelled.is_set() or time.monotonic() >= deadline:
                return False
            if reflecting:
                try:
                    reflection.verify(self, payload, material_claim)
                except ValueError:
                    return False
                except Exception:
                    raise JobStoreUnavailable("反思发送前核验不可用") from None
            try:
                fresh = store.dispatch_deadline(key, token)
                if fresh is None or store.clock() >= fresh:
                    return False
                if reflecting and store.clock() >= material_claim["expires_at"]:
                    return False
            except Exception:
                raise JobStoreUnavailable("作业发送前核验不可用") from None
            scheduler = self.scheduler
            return (not cancelled.is_set() and time.monotonic() < deadline
                    and (scheduler is None or (scheduler.healthy and not scheduler.closed
                                               and not scheduler.error)))

        # Only the private per-attempt client copies receive this capability.
        for _, model in worker.clients:
            if getattr(type(model), "_supports_job_send_guard", False) is True:
                model._job_send_guard = job_send_guard

        # The scheduler, not a browser request, owns and awaits the attempt.
        try:
            await worker._run(run_id, current["selected_scope"], current["question"],
                              current["prompt"], cancelled)
        finally:
            if reflecting and not worker.reflection_receipt:
                try:
                    await asyncio.to_thread(self.reflection_authority.hold, material_claim,
                                            "candidate_unconfirmed")
                except (ValueError, OSError, sqlite3.Error):
                    # A superseded/terminal claim is already conservative;
                    # no automatic release, re-claim or model resend.
                    pass

    async def request(self, method, name, params, data):
        if self.closed:
            raise KeyError(name)
        if self.scheduler is not None:
            self.scheduler.start()
            if method == "POST" and name == "reflect" and await asyncio.to_thread(reflection.enabled, self):
                if not isinstance(data, dict) or set(data) != {"batch_id"}:
                    raise ValueError("仅可选择已授权批次")
                prepared, _ = await asyncio.to_thread(reflection.prepare, self, data["batch_id"])
                if not self.scheduler.healthy or self.scheduler.closed:
                    raise ValueError("后台调度不可用")
                job = await self.scheduler._db(self.scheduler.store.submit_reflection, prepared)
                self.scheduler.wake.set()
                return job
            if name in ("jobs", "schedules", "schedule_create", "schedule_control") or name.startswith("job_"):
                return await self.scheduler.request(method, name, params, data)
            if method == "POST" and name in ("submit", "probe"):
                return await self.scheduler.legacy_submit(data, probe=(name == "probe"))
            if method == "GET" and name == "result":
                # A legacy client polls the stable job id returned as run_id.
                try:
                    return await self.scheduler.legacy_result(params.get("run_id", ""))
                except KeyError:
                    pass  # archived pre-scheduler run remains available
            if method == "POST" and name == "cancel":
                if (not isinstance(data, dict) or set(data) != {"run_id"}
                        or not isinstance(data["run_id"], str)
                        or not re.fullmatch("[a-f0-9]{32}", data["run_id"])):
                    raise ValueError("作业编号无效")
                try:
                    return await self.scheduler.legacy_cancel(data["run_id"])
                except KeyError:
                    pass
        elif name in ("job_status", "schedules") and method == "GET":
            return {"enabled": False}
        if method == "GET":
            if name == "status":
                if self.scheduler is not None:
                    legacy = await self.scheduler.legacy_state()
                    job_busy, active_run_id = legacy["busy"], legacy["active_run_id"]
                else:
                    job_busy, active_run_id = self.busy, self.job_id if self.busy else None
                return {"enabled": True, "jobs_enabled": self.scheduler is not None,
                        "model": sanitize_text(self.model.model),
                        "reflection_batches": [
                            {"batch_id": key, "project": spec["project"], "count": len(spec["refs"])}
                            for key, spec in self.reflection_batches.items()]
                            if await asyncio.to_thread(reflection.enabled, self) else [],
                        "system_prompt": self.prompt,
                        "fallback": sanitize_text(self.clients[1][1].model) if len(self.clients) > 1 else None,
                        "scopes": list(self.scopes), "busy": job_busy,
                        "active_run_id": active_run_id,
                        "limits": dict(self.budget),
                        "scope_options": {key: memory_access.scope_ui(scope)
                                          for key, scope in self.scopes.items() if not _legacy(scope)}}
            if name == "runs":
                page = int(params.get("page", "1"))
                if not 1 <= page <= 1000000:
                    raise ValueError("页码无效")
                return await asyncio.to_thread(self.archive.read, page=page)
            if name == "result":
                key = params.get("run_id", "")
                if not re.fullmatch("[a-f0-9]{32}", key):
                    raise KeyError(name)
                return await asyncio.to_thread(self.archive.read, key)
        if method != "POST" or name not in ("submit", "probe", "cancel"):
            raise KeyError(name)
        if not isinstance(data, dict):
            raise ValueError("参数类型不正确")
        if name == "cancel":
            if (set(data) != {"run_id"} or not isinstance(data["run_id"], str)
                    or not re.fullmatch("[a-f0-9]{32}", data["run_id"])):
                raise ValueError("作业编号无效")
            async with self.guard:
                key = data["run_id"]
                details = {"stop_reason": "cancelled", "error": "已取消，迟到结果将丢弃"}
                if self.job_id == key:
                    # Stop the in-process worker before yielding to SQLite.
                    # A cancellation request is fail closed even if archiving
                    # it fails. The compare-and-set determines terminal status.
                    if self.cancel_signal is not None:
                        self.cancel_signal.set()
                    # Keep a partial record of attempts already initiated; no
                    # late completion may rewrite the terminal receipt.
                    seen = deepcopy(self.active_attempts)
                    last = seen[-1] if seen else {}
                    details.update(attempts=seen, model_calls=len(seen),
                                   logical_model_calls=self.active_logical_calls,
                                   **retrieval.aggregate(seen),
                                   degraded=any(attempt.get("fallback") for attempt in seen),
                                   actual_model=last.get("provider_model") or last.get("model"))
                    if self.active_retrieval_details is not None:
                        # Preserve the latest completed read/phase even if
                        # cancellation wins the archive CAS during an update.
                        observed = deepcopy(self.active_retrieval_details)
                        observed["retrieval_stop_reason"] = (observed.get("retrieval_stop_reason")
                                                              or "cancelled")
                        details = {**observed, **details}
                    if self.job_started is not None:
                        details["elapsed_ms"] = round((time.monotonic() - self.job_started) * 1000)
                await asyncio.to_thread(self.archive.cancel, key, **sanitize_payload(details))
                result = await asyncio.to_thread(self.archive.read, key)
                return {"run_id": key, "status": result["status"]}
        key, scope, question, prompt, selected = self._parse_submission(data, name == "probe")
        # Legacy request idempotence remains compatible with existing archives.
        if selected is not None and not _legacy(selected):
            parameters = json.dumps(sanitize_payload({
                "prompt": prompt, "scope": selected, "budget": self.budget,
            }), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            fingerprint = hashlib.sha256(parameters.encode()).hexdigest()
        else:
            fingerprint = hashlib.sha256(prompt.encode()).hexdigest() if prompt else ""
        async with self.guard:
            if self.closed:
                raise KeyError(name)
            ticket, fresh = await asyncio.to_thread(
                self.archive.reserve, key, scope, question, self.model.model, self.busy, fingerprint
            )
            if fresh:
                self.job_id = ticket["run_id"]
                self.cancel_signal = asyncio.Event()
                self.active_attempts = []
                self.active_logical_calls = 0
                self.active_retrieval_details = None
                self.job_started = time.monotonic()
                self.active = asyncio.create_task(
                    self._run(self.job_id, selected, question, prompt, self.cancel_signal),
                    context=contextvars.Context()
                )
            return ticket

    def _parse_submission(self, data, probe):
        if not isinstance(data, dict):
            raise ValueError("参数类型不正确")
        selected = None
        if probe:
            if set(data) != {"request_id"}:
                raise ValueError("连接测试只接受请求编号")
            question, scope, prompt = "模型连接测试", "@probe", ""
        else:
            if set(data) - {"system_prompt", "filters"} != {"request_id", "scope_id", "question"}:
                raise ValueError("请提供请求编号、材料范围和问题")
            scope = data["scope_id"]
            question = data["question"]
            prompt = sanitize_text(inference.validate_prompt(data.get("system_prompt", self.prompt)))
            if not isinstance(scope, str) or scope not in self.scopes:
                raise ValueError("材料范围无效")
            configured = self.scopes[scope]
            if _legacy(configured):
                if "filters" in data:
                    raise ValueError("固定材料范围不支持筛选")
                selected = deepcopy(configured)
            else:
                selected = memory_access.narrow_scope(configured, data.get("filters", {}))
        key = data["request_id"]
        if not isinstance(key, str) or not isinstance(question, str):
            raise ValueError("参数类型不正确")
        question = question.strip()
        if not _ID.fullmatch(key) or not 1 <= len(question) <= 1000:
            raise ValueError("请求编号或问题长度无效")
        question = sanitize_text(question)
        return key, scope, question, prompt, selected

    async def _run(self, key, scope, question, prompt, cancelled):
        attempts = self.active_attempts
        probe = scope is None
        reflecting = self.reflection_payload is not None
        modern = not probe and not reflecting and not _legacy(scope)
        if modern and self.allow_followup:
            prompt = prompt + "\n" + FOLLOWUP_INSTRUCTIONS
        started = self.job_started or time.monotonic()
        deadline = started + self.timeout
        reader = self._reader(scope) if modern else None
        # A retrieval decision and its following synthesis share the original
        # per-job call and wall-clock limits. Fallback remains the existing
        # single switch within a logical invocation; never an extra round.
        initial_digest = None
        logical_calls = 0
        call_limit = self.budget["max_rounds"] + 1 if modern else 1
        final_synthesis_entered = False
        decisions = []

        def stopped():
            return self.closed or cancelled.is_set() or time.monotonic() >= deadline

        async def update(status, **fields):
            if self.closed or cancelled.is_set():
                return False
            last = attempts[-1] if attempts else {}
            usage = retrieval.aggregate(attempts)
            if not modern:
                # Preserve the R2-02 last-attempt fields; expose aggregate data
                # separately for new multi-call jobs.
                usage["usage"] = last.get("usage")
            details = {
                "attempts": deepcopy(attempts), **usage,
                "degraded": any(attempt.get("fallback") for attempt in attempts),
                "actual_model": last.get("provider_model") or last.get("model"),
                "elapsed_ms": round((time.monotonic() - started) * 1000),
            }
            details.update(model_calls=len(attempts), logical_model_calls=logical_calls)
            if reader is not None:
                self.active_retrieval_details = {**deepcopy(reader.details()),
                                                 "final_synthesis_entered": final_synthesis_entered,
                                                 "decision_checks": deepcopy(decisions)}
                details.update(self.active_retrieval_details)
                details.update(
                               final_answer_status=(status if status != "running" else
                                                    "pending" if final_synthesis_entered else "not_entered"),
                               final_refs=[row["ref"] for row in fields.get("sources", [])])
                # Keep the retrieval termination cause independent of the
                # final answer. A failure before retrieval terminated still
                # records its terminal cause; already latched stops survive.
                if status != "running" and not details.get("retrieval_stop_reason"):
                    details["retrieval_stop_reason"] = fields.get("stop_reason") or status
            details.update(fields)
            if initial_digest and attempts and status in ("completed", "insufficient"):
                details["initial_evidence_digest"] = initial_digest
            try:
                return await asyncio.to_thread(self.archive.transition, key, status, **sanitize_payload(details))
            except Exception:
                if self.before_dispatch is not None:
                    raise JobStoreUnavailable("作业档案状态不可用") from None
                raise

        async def finish_timeout():
            await update("timed_out", stop_reason="timeout",
                         error="模型或检索响应超时，迟到结果将丢弃")

        async def operation(awaitable):
            # Keep the occupied slot until the underlying operation returns.
            # Cancelling asyncio.to_thread alone cannot stop a started HTTP/DB
            # operation; a cancellation acknowledgement is not proof of stop.
            task = asyncio.create_task(awaitable)
            stop = asyncio.create_task(cancelled.wait())
            try:
                done, _ = await asyncio.wait({task, stop}, timeout=max(0, deadline - time.monotonic()),
                                             return_when=asyncio.FIRST_COMPLETED)
                if stop in done or cancelled.is_set():
                    await asyncio.gather(task, return_exceptions=True)
                    return None, False
                if task not in done or time.monotonic() >= deadline:
                    await finish_timeout()
                    await asyncio.gather(task, return_exceptions=True)
                    return None, False
                return task.result(), True
            finally:
                stop.cancel()
                await asyncio.gather(stop, return_exceptions=True)
                if not task.done():
                    # close() only; the caller has cancelled our job.
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        try:
            if not await update("running"):
                return
            if reflecting:
                rows = self.reflection_rows
                payload = reflection.reflection_claims.messages(rows)
            elif probe:
                rows = []
                payload = [{"role": "user", "content": "Reply with OK only."}]
            elif modern:
                candidate = deepcopy(reader)
                have, live = await operation(asyncio.to_thread(candidate.read))
                if not live:
                    return
                reader = candidate
                if not await update("running"):
                    return
                if not have:
                    await update("insufficient", unknown="指定范围内没有可引用的材料")
                    return
                payload = reader.payload(question, prompt)
            else:
                rows, live = await operation(asyncio.to_thread(self._snapshot, scope))
                if not live:
                    return
                rows = sanitize_payload(rows)
                if not rows:
                    await update("insufficient", unknown="指定范围内没有可引用的材料")
                    return
                payload = evidence.messages(question, rows)
                if prompt:
                    payload[0]["content"] = prompt + "\n" + payload[0]["content"]
                # question, quotes and prompt were filtered before JSON encoding.
                # Do not regex-filter serialized JSON (it may corrupt escapes).
            if self.scheduled and not probe:
                from .wake_evidence import wire_digest
                initial_digest = wire_digest(self, payload)
            while True:
                if stopped():
                    if not cancelled.is_set() and not self.closed:
                        await finish_timeout()
                    return
                if logical_calls >= call_limit:
                    # Defensive guard: the reader's round counter should
                    # reserve one call for a final, never rely on the model.
                    await update("failed", stop_reason="call_limit", error_code="call_limit",
                                 error="思考调用预算耗尽")
                    return
                if modern and not reader.can_query:
                    if final_synthesis_entered:
                        await update("failed", error_code="final_stage_reentered",
                                     error="最终作答阶段不可重复进入")
                        return
                    final_synthesis_entered = True
                # Persist intended dispatch phase before yielding to transport;
                # cancellation can now retain the phase and prior stop reason.
                if modern and not await update("running"):
                    return
                if stopped():
                    if not cancelled.is_set() and not self.closed:
                        await finish_timeout()
                    return
                logical_calls += 1
                self.active_logical_calls = logical_calls
                # Once the configured backup takes over, keep this job on that
                # backup. Do not repeatedly re-try the failing primary per round.
                start_index = 1 if any(attempt.get("fallback") for attempt in attempts) else 0
                message, live = await operation(inference.invoke(
                    self.clients, self.rates, payload, attempts, probe, deadline,
                    should_stop=stopped, start_index=start_index, before_dispatch=self.before_dispatch,
                    dispatch_blocked=self.dispatch_blocked,
                ))
                if not live:
                    return
                if attempts[-1].get("finish_reason") not in (None, "stop"):
                    await update("failed", error_code="incomplete_output",
                                 error="模型输出未正常结束，请检查结束原因")
                    return
                if probe:
                    if (message.get("tool_calls") or message.get("function_call")
                            or (message.get("content") or "").strip().upper() != "OK"):
                        raise ValueError("unexpected probe result")
                    answer = {"conclusion": "模型连接正常，已收到 OK 回复"}
                elif reflecting:
                    _, live = await operation(asyncio.to_thread(self.recheck_reflection))
                    if not live:
                        return
                    answer = reflection.result(self, message, rows)
                    _, live = await operation(asyncio.to_thread(self.finalize_reflection, answer))
                    if not live:
                        return
                    self.reflection_receipt = True
                    if answer["reflection"]["outcome"] == "unknown":
                        await update("insufficient", unknown=answer["reason"], **answer)
                        return
                elif not modern:
                    answer = evidence.parse(message, rows)
                    retrieval.validate_inline_refs(answer, {row["ref"] for row in answer["sources"]})
                else:
                    # A final-only prompt is enforced at the dispatch
                    # boundary; a model cannot self-authorize extra queries.
                    # Exact repeated queries are recognized by the reader
                    # before checking whether the anchor still has unseen data.
                    decision = {}
                    action, parsed = retrieval.parse(
                        message, reader.rows, allow_query=reader.can_query,
                        decision_out=decision, allow_followup=self.allow_followup,
                    )
                    if decision:
                        decisions.append({"call": logical_calls, **decision})
                    if action == "insufficient":
                        if not reader.stop_reason:
                            reader.stop("model_uncertain")
                        # A valid unknown is a legitimate answer, not an
                        # excuse to make another call. Preserve old display
                        # semantics for the initial zero-budget path only.
                        fields = {"unknown": "现有证据不足，无法确认"}
                        if reader.rounds == 0:
                            fields["stop_reason"] = "model_uncertain"
                        await update("insufficient", **fields)
                        return
                    if action == "query":
                        if not await update("running"):
                            return
                        if stopped():
                            if not cancelled.is_set() and not self.closed:
                                await finish_timeout()
                            return
                        candidate = deepcopy(reader)
                        try:
                            have, live = await operation(asyncio.to_thread(candidate.read, parsed))
                        except ValueError:
                            # The reader logs rejected queries without recording
                            # untrusted free-form text, SQL or paths.
                            reader = candidate
                            raise
                        if not live:
                            return
                        reader = candidate
                        if not await update("running"):
                            return
                        if not reader.rows:
                            await update("insufficient", unknown="指定范围内没有可引用的材料")
                            return
                        # A normal stop in the reader ends retrieval but not
                        # thought. Its payload is final-only unless the reader
                        # explicitly opened a bounded anchor recovery decision.
                        # The next iteration also checks deadline/cancellation.
                        payload = reader.payload(question, prompt)
                        continue
                    answer = parsed
                    if not reader.stop_reason:
                        reader.stop("final")
                if stopped():
                    if not self.closed and not cancelled.is_set():
                        await finish_timeout()
                    return
                await update("completed", **answer)
                return
        except JobStoreUnavailable:
            # The scheduler records the failure and halts new claims; a job
            # whose request may have been sent is never automatically retried.
            raise
        except retrieval.ResponseError as exc:
            # Only stable known error codes and static, safe diagnostic text
            # enter the archive; never persist the malformed model response.
            if reader is not None and exc.code == "final_only_query":
                reader.stop(reader.exhausted_reason)
            try:
                if stopped():
                    if not cancelled.is_set() and not self.closed:
                        await finish_timeout()
                else:
                    await update("failed", error_code=exc.code, error=str(exc))
            except JobStoreUnavailable:
                raise
            except Exception:
                LOG.error("思考档案写入失败")
        except Exception:
            LOG.warning("思考作业未完成，未记录原始请求或响应")
            try:
                if not cancelled.is_set() and not self.closed:
                    missing = attempts and attempts[-1].get("missing_key")
                    if time.monotonic() >= deadline:
                        await finish_timeout()
                    else:
                        await update("failed", error="未提供模型密钥" if missing else
                                     "材料读取、模型调用或结果核验失败")
            except JobStoreUnavailable:
                raise
            except Exception:
                LOG.error("思考档案写入失败")

    async def close(self):
        if self.scheduler is not None:
            # Drain/cancel the scheduler before closing host-owned services.
            await self.scheduler.close()
        async with self.guard:
            self.closed = True
            if self.busy:
                self.active.cancel()
                await asyncio.gather(self.active, return_exceptions=True)
                try:
                    details = deepcopy(self.active_retrieval_details) or {}
                    if self.active_retrieval_details is not None:
                        details["retrieval_stop_reason"] = (details.get("retrieval_stop_reason")
                                                            or "interrupted")
                    seen = deepcopy(self.active_attempts)
                    details.update(attempts=seen, model_calls=len(seen),
                                   logical_model_calls=self.active_logical_calls,
                                   **retrieval.aggregate(seen), stop_reason="interrupted")
                    await asyncio.to_thread(self.archive.transition, self.job_id, "interrupted", **details)
                except Exception:
                    LOG.warning("思考作业中断状态待下次启动核对")
