"""R2 manual jobs. Only the authenticated standalone dashboard calls this module."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import hashlib
import re
import time
from copy import deepcopy

from .archive import Archive
from . import evidence, inference

LOG = logging.getLogger(__name__)
_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")


def build(directory, owner, settings, models, *, factory=None):
    """Fail closed without affecting the existing chat host."""
    if not isinstance(settings, dict) or settings.get("enabled") is not True:
        return None
    try:
        clients, rates = inference.clients(settings, models, factory)
        prompt = inference.validate_prompt(settings.get("system_prompt", ""))
        scopes = settings["scopes"]
        timeout = settings.get("timeout_seconds", 30)
        if not isinstance(scopes, dict) or not scopes or len(scopes) > 32:
            raise ValueError
        for name, scope in scopes.items():
            if not _ID.fullmatch(name):
                raise ValueError
            evidence.validate_scope(scope)
        if type(timeout) not in (float, int) or not 0 < timeout <= 120:
            raise ValueError
        return Thinker(directory, owner, clients, deepcopy(scopes), timeout, rates, prompt)
    except Exception:
        LOG.warning("思考模块配置或档案不可用，保持关闭")
        return None


class Thinker:
    def __init__(self, directory, owner, clients, scopes, timeout, rates, prompt):
        self.owner = owner
        self.clients = clients
        self.model = clients[0][1]
        self.rates = rates
        self.prompt = prompt
        self.scopes = scopes
        self.timeout = timeout
        self.archive = Archive(directory, owner)
        self.source = directory / "cyrene_memory.db"
        self.guard = asyncio.Lock()
        self.active = None
        self.job_id = None
        self.closed = False

    @property
    def busy(self):
        return self.active is not None and not self.active.done()

    async def request(self, method, name, params, data):
        if self.closed:
            raise KeyError(name)
        if method == "GET":
            if name == "status":
                return {"enabled": True, "model": self.model.model,
                        "system_prompt": self.prompt,
                        "fallback": self.clients[1][1].model if len(self.clients) > 1 else None,
                        "scopes": list(self.scopes), "busy": self.busy}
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
        if method != "POST" or name not in ("submit", "probe"):
            raise KeyError(name)
        probe = name == "probe"
        if not isinstance(data, dict):
            raise ValueError("参数类型不正确")
        if probe:
            if set(data) != {"request_id"}:
                raise ValueError("连接测试只接受请求编号")
            question, scope, prompt = "模型连接测试", "@probe", ""
        else:
            if set(data) - {"system_prompt"} != {"request_id", "scope_id", "question"}:
                raise ValueError("请提供请求编号、材料范围和问题")
            scope = data["scope_id"]
            question = data["question"]
            prompt = inference.validate_prompt(data.get("system_prompt", self.prompt))
            if not isinstance(scope, str) or scope not in self.scopes:
                raise ValueError("材料范围无效")
        key = data["request_id"]
        if not isinstance(key, str) or not isinstance(question, str):
            raise ValueError("参数类型不正确")
        question = question.strip()
        if not _ID.fullmatch(key) or not 1 <= len(question) <= 1000:
            raise ValueError("请求编号或问题长度无效")
        fingerprint = hashlib.sha256(prompt.encode()).hexdigest() if prompt else ""
        async with self.guard:
            if self.closed:
                raise KeyError(name)
            ticket, fresh = await asyncio.to_thread(
                self.archive.reserve, key, scope, question, self.model.model, self.busy, fingerprint
            )
            if fresh:
                self.job_id = ticket["run_id"]
                self.active = asyncio.create_task(
                    self._run(self.job_id, scope, question, prompt), context=contextvars.Context()
                )
            return ticket

    async def _run(self, key, scope, question, prompt):
        attempts = []
        probe = scope == "@probe"
        started = time.monotonic()

        async def finish(status, **fields):
            if not self.closed:
                last = attempts[-1] if attempts else {}
                await asyncio.to_thread(self.archive.transition, key, status,
                                        attempts=deepcopy(attempts), usage=last.get("usage"),
                                        degraded=len(attempts) > 1,
                                        actual_model=last.get("provider_model") or last.get("model"),
                                        elapsed_ms=round((time.monotonic() - started) * 1000),
                                        **fields)

        try:
            if not await asyncio.to_thread(self.archive.transition, key, "running"):
                return
            if probe:
                rows = []
                payload = [{"role": "user", "content": "Reply with OK only."}]
            else:
                rows = await asyncio.to_thread(evidence.snapshot, self.source, self.owner,
                                               self.scopes[scope])
                if not rows:
                    await finish("insufficient", unknown="指定范围内没有可引用的材料")
                    return
                payload = evidence.messages(question, rows)
                if prompt:
                    payload[0]["content"] = prompt + "\n" + payload[0]["content"]
            if self.closed:
                return
            call = asyncio.create_task(inference.invoke(
                self.clients, self.rates, payload, attempts, probe, time.monotonic() + self.timeout))
            try:
                done, _ = await asyncio.wait({call}, timeout=self.timeout)
                if not done:
                    await finish("timed_out", error="模型响应超时，迟到结果将丢弃")
                    # Keep the slot until the underlying HTTP request really finishes.
                    await asyncio.gather(call, return_exceptions=True)
                    return
                message = call.result()
                if attempts[-1].get("finish_reason") not in (None, "stop"):
                    await finish("failed", error="模型输出未正常结束，请检查结束原因")
                    return
                if probe:
                    if (message.get("tool_calls") or message.get("function_call")
                            or (message.get("content") or "").strip().upper() != "OK"):
                        raise ValueError("unexpected probe result")
                    answer = {"conclusion": "模型连接正常，已收到 OK 回复"}
                else:
                    answer = evidence.parse(message, rows)
                await finish("completed", **answer)
            finally:
                if not call.done():
                    call.cancel()
                    await asyncio.gather(call, return_exceptions=True)
        except Exception:
            LOG.warning("思考作业未完成，未记录原始请求或响应")
            try:
                missing = attempts and attempts[-1].get("missing_key")
                await finish("failed", error="未提供模型密钥" if missing else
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
                    await asyncio.to_thread(self.archive.transition, self.job_id, "interrupted")
                except Exception:
                    LOG.warning("思考作业中断状态待下次启动核对")
