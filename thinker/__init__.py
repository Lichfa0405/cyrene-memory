"""R2 manual jobs. Only the authenticated standalone dashboard calls this module."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import re
import time
from copy import deepcopy

from .archive import Archive
from . import evidence

LOG = logging.getLogger(__name__)
_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")


def build(directory, owner, settings, models):
    """Fail closed without affecting the existing chat host."""
    if not isinstance(settings, dict) or settings.get("enabled") is not True:
        return None
    try:
        alias = settings["model"]
        model = models[alias]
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
        return Thinker(directory, owner, model, deepcopy(scopes), timeout)
    except Exception:
        LOG.warning("思考模块配置或档案不可用，保持关闭")
        return None


class Thinker:
    def __init__(self, directory, owner, model, scopes, timeout):
        self.owner = owner
        self.model = model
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
        if method != "POST" or name != "submit":
            raise KeyError(name)
        if not isinstance(data, dict) or set(data) != {"request_id", "scope_id", "question"}:
            raise ValueError("请提供请求编号、材料范围和问题")
        key, scope, question = data["request_id"], data["scope_id"], data["question"]
        if not all(isinstance(v, str) for v in (key, scope, question)):
            raise ValueError("参数类型不正确")
        question = question.strip()
        if not _ID.fullmatch(key) or scope not in self.scopes or not 1 <= len(question) <= 1000:
            raise ValueError("请求编号、材料范围或问题长度无效")
        async with self.guard:
            if self.closed:
                raise KeyError(name)
            ticket, fresh = await asyncio.to_thread(
                self.archive.reserve, key, scope, question, self.model.model, self.busy
            )
            if fresh:
                self.job_id = ticket["run_id"]
                self.active = asyncio.create_task(
                    self._run(self.job_id, scope, question), context=contextvars.Context()
                )
            return ticket

    async def _run(self, key, scope, question):
        started = time.monotonic()

        async def finish(status, **fields):
            if not self.closed:
                await asyncio.to_thread(self.archive.transition, key, status,
                                        elapsed_ms=round((time.monotonic() - started) * 1000),
                                        **fields)

        try:
            if not await asyncio.to_thread(self.archive.transition, key, "running"):
                return
            rows = await asyncio.to_thread(evidence.snapshot, self.source, self.owner,
                                           self.scopes[scope])
            if not rows:
                await finish("insufficient", unknown="指定范围内没有可引用的材料")
                return
            if self.closed:
                return
            payload = evidence.messages(question, rows)
            call = asyncio.create_task(self.model.complete(payload, tools=None,
                                                           use_system_prompt=False))
            try:
                done, _ = await asyncio.wait({call}, timeout=self.timeout)
                if not done:
                    await finish("timed_out", error="模型响应超时，迟到结果将丢弃")
                    # Keep the slot until the underlying HTTP request really finishes.
                    await asyncio.gather(call, return_exceptions=True)
                    return
                answer = evidence.parse(call.result(), rows)
                await finish("completed", **answer)
            finally:
                if not call.done():
                    call.cancel()
                    await asyncio.gather(call, return_exceptions=True)
        except Exception:
            LOG.warning("思考作业未完成，未记录原始请求或响应")
            try:
                await finish("failed", error="材料读取、模型调用或结果核验失败")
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
