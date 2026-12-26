"""Manual jobs. Only the authenticated standalone dashboard calls this module."""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import re
import time
from copy import deepcopy

from .archive import Archive
from . import evidence, inference, memory_access, retrieval
from .privacy import sanitize_text, sanitize_payload

LOG = logging.getLogger(__name__)
_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")


def _legacy(scope):
    return set(scope) == {"event_ids", "task_ids", "since", "until"}


def build(directory, owner, settings, models, *, factory=None):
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
        return Thinker(directory, owner, clients, deepcopy(scopes), timeout, rates, prompt, budget)
    except Exception:
        LOG.warning("思考模块配置或档案不可用，保持关闭")
        return None


class Thinker:
    def __init__(self, directory, owner, clients, scopes, timeout, rates, prompt, budget):
        self.owner = owner
        self.clients = clients
        self.model = clients[0][1]
        self.rates = rates
        self.prompt = sanitize_text(prompt)
        self.scopes = scopes
        self.timeout = timeout
        self.budget = budget
        self.archive = Archive(directory, owner)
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

    async def request(self, method, name, params, data):
        if self.closed:
            raise KeyError(name)
        if method == "GET":
            if name == "status":
                return {"enabled": True, "model": sanitize_text(self.model.model),
                        "system_prompt": self.prompt,
                        "fallback": sanitize_text(self.clients[1][1].model) if len(self.clients) > 1 else None,
                        "scopes": list(self.scopes), "busy": self.busy,
                        "active_run_id": self.job_id if self.busy else None,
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
        probe = name == "probe"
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

    async def _run(self, key, scope, question, prompt, cancelled):
        attempts = self.active_attempts
        probe = scope is None
        modern = not probe and not _legacy(scope)
        started = self.job_started or time.monotonic()
        deadline = started + self.timeout
        reader = retrieval.Retrieval(self.source, self.owner, scope, self.budget) if modern else None
        # A retrieval decision and its following synthesis share the original
        # per-job call and wall-clock limits. Fallback remains the existing
        # single switch within a logical invocation; never an extra round.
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
            return await asyncio.to_thread(self.archive.transition, key, status, **sanitize_payload(details))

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
            if probe:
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
                rows, live = await operation(asyncio.to_thread(evidence.snapshot, self.source, self.owner, scope))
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
                    should_stop=stopped, start_index=start_index,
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
                        decision_out=decision,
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
            except Exception:
                LOG.error("思考档案写入失败")

    async def close(self):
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
