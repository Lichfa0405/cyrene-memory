import asyncio
import time
import sqlite3
import json
import math
import os
from weakref import WeakKeyDictionary

try:
    from astrbot.api import logger
    from astrbot.api.event import AstrMessageEvent, filter
    from astrbot.api.provider import LLMResponse, ProviderRequest
    from astrbot.api.star import Context, Star, register
except ModuleNotFoundError as exc:
    if exc.name != "astrbot":
        raise
    from .standalone_host import (
        AstrMessageEvent,
        Context,
        LLMResponse,
        ProviderRequest,
        Star,
        filter,
        logger,
        register,
    )

try:
    from . import core_shadow, private_recall
except ImportError:  # 单文件加载时退化为顶层导入
    import core_shadow
    import private_recall
from .data_reader import LivingMemoryReader
from .storage import CyreneStorage, has_sections
from .embedding_engine import EmbeddingEngine, vector_to_blob, blob_to_vector, cosine_similarity
from .recall import recall as recall_evidence
from .recall import is_current_progress_query, recall_tasks
from .page_api import CyrenePageApi
from .remote_page import RemotePageApi
from .remote_memory import MemoryBridgeError, RemoteMemory, via_memory_service
from . import everos_gray
from .pilot_bridge import build_pilot
from .commitment_entry import (
    CommitmentEntry,
    CommitmentEntryError,
    message_id_for,
    occurred_at_for,
)


@register("astrbot_plugin_cyrene_memory", "Lichfa0405", "基于 Cyrene Agent 理念的分层记忆插件，只读兼容 LivingMemory", "v2.3.9", "https://github.com/Lichfa0405/cyrene-memory")
class CyreneMemoryPlugin(Star):
    def __init__(self, context: Context, config: dict):
        super().__init__(context)
        self.config = config
        self.pilot = build_pilot()
        remote_config = config.get("remote_memory", {})
        self.remote_memory = None
        if remote_config.get("enabled", False):
            self.remote_memory = RemoteMemory(remote_config)
            self._pilot_direct = WeakKeyDictionary()
            # remote 模式下不打开本地库：记忆读写与面板都经桥接交给独立程序，
            # 保证只有一处写入口径（因此不设置 self.storage）。
            self._setup_page_api(remote=True)
            return
        self.reader = LivingMemoryReader(config)
        self.storage = self._open_storage()
        self.embedder = EmbeddingEngine(config)

        # 影子召回：只为对照记账，默认关；Core 缺席也不影响插件启动
        try:
            self.core_shadow = core_shadow.build_from_config(config, log=logger)
            if self.core_shadow.enabled:
                logger.info('[Cyrene Memory] Core 影子已启用（只记日志，不改变返回）')
        except Exception as e:
            self.core_shadow = None
            logger.warning(f'[Cyrene Memory] Core 影子初始化失败: {e}')

        # 授权私聊的 Core 回忆回复接线：默认关，只有唯一一条授权私聊入口生效
        try:
            self.private_pilot = private_recall.build_from_config(config, log=logger)
            if self.private_pilot.enabled:
                logger.info('[Cyrene Memory] Core 回忆回复接线已启用（仅授权私聊）')
        except Exception as e:
            self.private_pilot = None
            logger.warning(f'[Cyrene Memory] Core 回忆接线初始化失败: {e}')
        self._pilot_direct: WeakKeyDictionary[AstrMessageEvent, str] = WeakKeyDictionary()

        # 承诺录入入口：复用 core_shadow 的授权映射与库路径，缺配置则不启用
        try:
            self.commitments = self._build_commitment_entry(config)
            if self.commitments is not None:
                logger.info('[Cyrene Memory] 承诺录入入口已启用')
        except Exception as e:
            self.commitments = None
            logger.warning(f'[Cyrene Memory] 承诺入口初始化失败: {e}')

        # 后台任务登记（重载时统一取消，不留孤儿）与查询向量缓存（同一轮不重复请求）
        self._bg_tasks = set()
        self._qvec_cache = {}
        self._qvec_ttl = 300.0
        self._qvec_max = 64
        self._embed_cooldown_until = 0.0

        inj = config.get("memory_injection", {})
        self.inject_enabled = inj.get("enabled", True)
        self.inject_l0 = inj.get("inject_l0", True)
        self.inject_l1 = inj.get("inject_l1", True)
        self.inject_l2 = inj.get("inject_l2", True)
        self.inject_lm = inj.get("inject_livingmemory", True)
        self.max_chars = inj.get("max_chars", 3500)
        self.inject_recall = inj.get("inject_recall", True)
        logger.info(f"[Cyrene Memory] 注入: enabled={self.inject_enabled} max_chars={self.max_chars}")

        self._setup_page_api()

    def _setup_page_api(self, remote: bool = False):
        self.page_api = None
        if hasattr(self.context, "register_web_api"):
            try:
                if remote:
                    self.page_api = RemotePageApi(self)
                else:
                    self.page_api = CyrenePageApi(self, getattr(self.context, "page_request", None))
                self.page_api.register_routes()
                logger.info("[Cyrene Memory] 官方页面 API 已注册")
            except Exception as e:
                logger.warning(f"[Cyrene Memory] 页面 API 注册失败: {e}")

    def _open_storage(self):
        return CyreneStorage()

    # ---------- 承诺入口 ----------
    def _build_commitment_entry(self, config: dict):
        """按授权映射与 Core 库路径构造承诺入口；缺映射则返回 None。"""

        from .core_shadow import _DEFAULT_DB, _parse_subject_map

        raw_map = config.get("core_shadow_subject_map")
        if not raw_map:
            raw_map = config.get("commitment_subject_map")
        subject_map = _parse_subject_map(raw_map)
        if not subject_map:
            return None
        db_path = str(
            config.get("core_shadow_db")
            or config.get("commitment_db")
            or _DEFAULT_DB
        )
        return CommitmentEntry(db_path, subject_map, logger=logger)

    def _commit_identity(self, event):
        """从可信事件字段取身份：返回 (subject, actor, session_id, namespace)。"""

        if event is None or self.commitments is None:
            return None
        if not self._is_private_chat(event):
            return None
        raw_actor = event.get_sender_id()
        if not raw_actor:
            sender = getattr(getattr(event, "message_obj", None), "sender", None)
            raw_actor = getattr(sender, "user_id", None)
        actor = self._normalize_actor(raw_actor)
        namespace = event.get_platform_id()
        namespace = "" if namespace is None else str(namespace)
        session_id = event.get_session_id()
        session_id = "" if session_id is None else str(session_id)
        if not actor or not session_id:
            return None
        subject = self.commitments.resolve_subject(namespace, actor)
        if not subject:
            return None
        return subject, actor, session_id, namespace

    @staticmethod
    def _commit_denied_reply():
        """群聊不吐露承诺信息；未授权身份也不解释原因。"""

        return "这里不方便谈这类事，私聊找我吧。"

    @filter.command("cyrene_commit")
    @via_memory_service()
    async def cyrene_commit(self, event: AstrMessageEvent):
        """登记一句承诺原话，返回待确认候选（确认前查不到任何承诺）。"""

        ident = self._commit_identity(event)
        if ident is None:
            yield event.plain_result(self._commit_denied_reply())
            return
        subject, actor, session_id, _namespace = ident
        parts = event.message_str.strip().split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            yield event.plain_result("用法: /cyrene_commit 你的原话")
            return
        text = parts[1].strip()
        try:
            timestamp = float(event.message_obj.timestamp)
        except Exception:
            timestamp = time.time()
        try:
            ticket = self.commitments.record(
                subject_id=subject,
                participant_id=actor,
                session_id=session_id,
                message_id=message_id_for(session_id, timestamp, text),
                text=text,
                occurred_at=occurred_at_for(timestamp),
                namespace_id=_namespace,
            )
        except CommitmentEntryError as e:
            yield event.plain_result(f"登记失败：{e}")
            return
        yield event.plain_result(
            f"已登记，待确认候选 {ticket.candidate_id}\n原话：{ticket.text}\n"
            f"用 /cyrene_confirm {ticket.candidate_id} 确认"
        )

    @filter.command("cyrene_confirm")
    @via_memory_service()
    async def cyrene_confirm(self, event: AstrMessageEvent):
        """由候选所属身份显式确认，确认后才写入承诺。"""

        ident = self._commit_identity(event)
        if ident is None:
            yield event.plain_result(self._commit_denied_reply())
            return
        subject = ident[0]
        parts = event.message_str.strip().split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            yield event.plain_result("用法: /cyrene_confirm 候选ID")
            return
        try:
            result = self.commitments.confirm(
                subject_id=subject,
                participant_id=ident[1],
                namespace_id=ident[3],
                candidate_id=parts[1].strip(),
            )
        except CommitmentEntryError as e:
            yield event.plain_result(f"确认失败：{e}")
            return
        suffix = "（此前已确认，幂等返回）" if result["already_confirmed"] else ""
        yield event.plain_result(f"已确认承诺 {result['commitment_id']}{suffix}\n{result['text']}")

    @filter.command("cyrene_commitments")
    @via_memory_service()
    async def cyrene_commitments(self, event: AstrMessageEvent):
        """按当前身份找回已确认的承诺，并列出出处。"""

        ident = self._commit_identity(event)
        if ident is None:
            yield event.plain_result(self._commit_denied_reply())
            return
        subject = ident[0]
        parts = event.message_str.strip().split(maxsplit=1)
        query = parts[1].strip() if len(parts) > 1 and parts[1].strip() else "承诺"
        try:
            hits = self.commitments.find(subject_id=subject, query=query)
        except CommitmentEntryError as e:
            yield event.plain_result(f"查询失败：{e}")
            return
        if not hits:
            yield event.plain_result("没有找到已确认的承诺。")
            return
        lines = ["【已确认承诺】"]
        for i, hit in enumerate(hits, 1):
            refs = "、".join(
                f"{r['session_id']}#{r['message_id']}" for r in hit["source_refs"]
            ) or "无出处"
            lines.append(f"{i}. {hit['text']}  ← 出处 {refs}")
        yield event.plain_result("\n".join(lines))

    # ---------- 记忆注入钩子 ----------
    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        gray_context = ""
        # Optional read-only EverOS gray adapter; default off, exact UMO allowlist.
        adapter = getattr(self, "everos_adapter", None)
        if adapter is not None:
            adapter_config = getattr(adapter, "config", None)
            umo_key = everos_gray.identity_key(event)
            session_key = event.get_session_id() if hasattr(event, "get_session_id") else ""
            if adapter_config is None:
                # Legacy synthetic adapters without config keep old session-key and raw context.
                route_key = session_key
                route_ok = True
            else:
                route_key = everos_gray.resolve_route_key(
                    getattr(adapter_config, "allowed_prefixes", ()),
                    umo_key,
                    session_key,
                    getattr(adapter_config, "session_routes", None),
                )
                route_ok = bool(route_key)
            adapter_query = (getattr(event, "message_str", "") or "").strip()
            if route_ok and adapter.should_handle(route_key):
                wait_limit = max(0.05, float(getattr(adapter, "query_timeout_seconds", 2.0) or 2.0))
                observe_path = getattr(getattr(adapter, "config", None), "observe_path", "")
                max_chars = int(getattr(getattr(adapter, "config", None), "max_injection_chars", 3500) or 3500)
                try:
                    adapter_result = await asyncio.wait_for(
                        asyncio.to_thread(adapter.answer_context, route_key, adapter_query),
                        timeout=wait_limit,
                    )
                except asyncio.TimeoutError:
                    adapter_result = {
                        "enabled": False, "route": "fallback_everos_unavailable",
                        "context": "", "sources": [], "fallback": "everos_timeout",
                        "everos_calls": 0, "injection_chars": 0, "writes": 0,
                    }
                    logger.warning(f"[Cyrene Memory] EverOS 查询超时（{wait_limit:.2f}s），回退原 Cyrene 路径")
                except Exception as e:  # noqa: BLE001 - adapter failures must not break recall
                    adapter_result = {
                        "enabled": False, "route": "fallback_everos_unavailable",
                        "context": "", "sources": [], "fallback": "everos_error",
                        "everos_calls": 0, "injection_chars": 0, "writes": 0,
                    }
                    logger.warning(f"[Cyrene Memory] EverOS 查询失败（{type(e).__name__}），回退原 Cyrene 路径")
                self.last_everos_result = adapter_result
                result_writes = max(0, int(adapter_result.get("writes", 0) or 0))
                if adapter_result.get("enabled"):
                    if adapter_result.get("clarify"):
                        # R1 (Issue #16): the read-only adapter must never
                        # intercept the message.  A legacy clarify from an old
                        # adapter is ignored here; the original message keeps
                        # flowing into the normal Cyrene chain untouched.
                        logger.info(
                            "[Cyrene Memory] 忽略旧适配器 clarify，原始消息继续原链路 route=%s",
                            adapter_result.get("route", "everos"),
                        )
                        everos_gray.observe(observe_path, {"umo": umo_key, "route": "clarify_ignored", "sources": len(adapter_result.get("sources") or []), "writes": result_writes})
                    if adapter_result.get("context"):
                        if adapter_config is None:
                            gray_context = (adapter_result.get("context") or "").strip()
                        else:
                            # Leave room for the original Cyrene memory block too.
                            everos_budget = min(max_chars, max(400, int(max_chars * 0.6)))
                            gray_context = everos_gray.prepare_context(
                                adapter_result["context"], max_chars=everos_budget
                            )
                        if gray_context:
                            req.prompt = gray_context + "\n\n" + req.prompt
                        everos_gray.observe(observe_path, {
                            "umo": umo_key, "route": adapter_result.get("route", "everos"),
                            "sources": len(adapter_result.get("sources") or []),
                            "injection_chars": len(gray_context), "writes": result_writes,
                            "duplicate_sources": max(0, len(adapter_result.get("sources") or []) - len(set(adapter_result.get("sources") or []))),
                        })
                    else:
                        logger.info("[Cyrene Memory] EverOS 无可用内容，继续原 Cyrene 记忆链")
                if not adapter_result.get("enabled") or not gray_context:
                    everos_gray.observe(observe_path, {"umo": umo_key, "route": adapter_result.get("route", "fallback"), "fallback": adapter_result.get("fallback", ""), "sources": 0, "injection_chars": 0, "writes": result_writes})
                # EverOS hit no longer returns: original Cyrene memory still runs within total budget.
        if getattr(self, "remote_memory", None) is not None:
            await self._request_remote_memory(event, req)
            return
        if not self._is_private_chat(event):
            return
        query = (getattr(event, "message_str", "") or "").strip()

        # 授权私聊策略优先：命中就替换本轮记忆块，未命中/失败才走老链路。
        pilot_result = await self._private_recall_plan(event, query)
        if pilot_result is not None:
            message, plan = pilot_result
            if plan.decision in (private_recall.CLARIFY, private_recall.BLANK):
                if await self._stop_with_direct_reply(event, plan.text):
                    if plan.decision == private_recall.CLARIFY:
                        pilot = getattr(self, "private_pilot", None)
                        try:
                            if pilot is not None:
                                pilot.remember_clarification(message, plan)
                        except Exception as e:  # noqa: BLE001 - 登记失败不影响已直出
                            logger.warning(
                                "[Cyrene Memory] Core 澄清候选登记失败: %s",
                                type(e).__name__,
                            )
                    logger.info(
                        "[Cyrene Memory] Core 回忆接线直出并停止模型调用 decision=%s",
                        plan.decision,
                    )
                    return
            try:
                req.prompt = self._pilot_direct_prompt(plan.text, req.prompt)
                self._pilot_direct[event] = plan.text
                logger.info(
                    "[Cyrene Memory] Core 回忆接线直出 %s evidence=%d citations=%d",
                    plan.decision, len(plan.evidence_ids), len(plan.citations),
                )
            except Exception as e:
                logger.warning("[Cyrene Memory] Core 回忆接线应用失败，回退: %s", type(e).__name__)
            else:
                return

        if not self.inject_enabled:
            return

        user_id = event.get_sender_id()
        if not user_id:
            return
        block = await self._build_memory_block(user_id, query, event=event)
        if not block:
            return

        try:
            # 优先拼到本轮 prompt 前缀，保护 system_prompt 的缓存
            if hasattr(req, "prompt") and isinstance(req.prompt, str):
                if gray_context:
                    tail = req.prompt[len(gray_context) + 2:] if req.prompt.startswith(gray_context + "\n\n") else req.prompt
                    sep = "\n\n" if tail else ""
                    budget = int(getattr(self, "max_chars", 3500) or 3500)
                    combined = everos_gray.merge_contexts(
                        gray_context, block, max_chars=max(0, budget - len(sep))
                    )
                    req.prompt = combined + sep + tail
                else:
                    req.prompt = block + "\n\n" + req.prompt
                logger.info(f"[Cyrene Memory] 已注入记忆块 ({len(block)} 字符)")
            else:
                logger.warning("[Cyrene Memory] req.prompt 不可用，跳过注入")
        except Exception as e:
            logger.warning(f"[Cyrene Memory] 注入失败: {e}")

    async def _request_remote_memory(self, event, req):
        identity = self.remote_memory.identity(event)
        if identity is None or self._is_cron_event(event):
            return
        try:
            result = await self.remote_memory.call(
                identity, "prepare", text=event.message_str or ""
            )
        except MemoryBridgeError:
            logger.warning("[Cyrene Memory] 独立服务召回失败，本轮继续普通对话")
            return
        direct = result.get("direct")
        if direct:
            if await self._stop_with_direct_reply(event, direct):
                await self._record_remote_response(event, direct)
                return
            self._pilot_direct[event] = direct
            req.prompt = self._pilot_direct_prompt(direct, req.prompt)
        elif isinstance(req.prompt, str):
            req.prompt = (result.get("prefix") or "") + req.prompt

    async def _record_remote_response(self, event, completion):
        identity = self.remote_memory.identity(event)
        if identity is None or self._is_cron_event(event):
            return
        try:
            await self.remote_memory.call(
                identity, "record", text=event.message_str or "", reply=completion or ""
            )
        except MemoryBridgeError:
            logger.warning("[Cyrene Memory] 本轮记忆写入未能确认")

    async def _stop_with_direct_reply(self, event, text: str) -> bool:
        """澄清/留白在请求前直接发出并停止事件，从源头跳过模型调用。"""
        if not callable(getattr(event, "stop_event", None)) or not callable(
            getattr(event, "send", None)
        ):
            return False
        try:
            from astrbot.api.event import MessageChain
            from astrbot.api.message_components import Plain
        except ImportError:  # 老宿主没有公开发送类型，退回原 prompt 注入路径
            return False
        try:
            event.stop_event()
            await event.send(MessageChain([Plain(text)]))
        except Exception as e:  # noqa: BLE001 - 直出失败不能让回复链路报错
            logger.warning(
                "[Cyrene Memory] Core 回忆接线直出失败: %s", type(e).__name__
            )
            return False
        return True

    def _apply_pilot_direct_response(self, event, resp) -> None:
        """答案/部分作答直出兜底：直发失败时仍用策略文案覆盖模型输出。"""
        # A response may only consume text staged by its own request event.
        text = self._pilot_direct.pop(event, None)
        if text is None:
            return
        try:
            if hasattr(resp, "completion_text"):
                resp.completion_text = text
            elif hasattr(resp, "text"):
                resp.text = text
            logger.info("[Cyrene Memory] Core 回忆接线直出已覆盖回复")
        except Exception as e:
            logger.warning(f"[Cyrene Memory] Core 回忆接线直出覆盖失败: {e}")



    async def _async_embed_and_save(self, record_id: int, record_type: str, text: str):
        vec = await self.embedder.get_embedding(text)
        if vec:
            self.storage.save_embedding(record_id, record_type, vector_to_blob(vec))
            logger.info(f"[Cyrene Memory] 向量化成功: {record_type} ID={record_id}")

    def _spawn_l1_embed(self, rid, key: str, value: str):
        """发起 L1 向量化，不阻塞调用方；embedder 未启用或不在事件循环里就跳过"""
        if not rid or not getattr(self, 'embedder', None) or not getattr(self.embedder, 'enabled', False):
            return
        import asyncio
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._track(loop.create_task(self._async_embed_and_save(rid, 'l1', f"{key}: {value}")))

    def _spawn_event_embed(self, rid, content: str):
        """发起 event_stream 原文向量化（第四层），不阻塞调用方"""
        if not rid or not content:
            return
        if not getattr(self, 'embedder', None) or not getattr(self.embedder, 'enabled', False):
            return
        import asyncio
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._track(loop.create_task(self._async_embed_and_save(rid, 'event', content)))

    def _spawn_l2_embed(self, rid, content: str):
        """发起 L2 向量化，不阻塞调用方；embedder 未启用或不在事件循环里就跳过"""
        if not rid or not getattr(self, 'embedder', None) or not getattr(self.embedder, 'enabled', False):
            return
        import asyncio
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._track(loop.create_task(self._async_embed_and_save(rid, 'l2', content)))

    def _track(self, task):
        """登记后台任务，结束后自动摘除。"""
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def _query_vector(self, query: str):
        """查询向量：先查缓存，再带上失败冷却。

        同一轮注入里 L2 召回、L1 召回、原文证据都会要同一份查询向量，
        以前是三处各发一次 120 秒超时的请求；现在只发一次。
        embedding 服务挂掉时冷却 120 秒，避免每轮都卡满超时。
        """
        if not query or not getattr(self, 'embedder', None) or not getattr(self.embedder, 'enabled', False):
            return None
        import time
        now = time.time()
        hit = self._qvec_cache.get(query)
        if hit and now - hit[0] < self._qvec_ttl:
            return hit[1]
        if now < self._embed_cooldown_until:
            return None
        try:
            vec = await self.embedder.get_embedding(query)
        except Exception as e:
            self._embed_cooldown_until = time.time() + 120
            logger.warning(f"[Cyrene Memory] 查询向量失败，冷却 120s: {e}")
            return None
        if vec:
            if len(self._qvec_cache) >= self._qvec_max:
                oldest = min(self._qvec_cache, key=lambda k: self._qvec_cache[k][0])
                self._qvec_cache.pop(oldest, None)
            self._qvec_cache[query] = (time.time(), vec)
        return vec

    async def terminate(self):
        """插件重载/卸载：取消登记过的后台任务，并清掉向量缓存。"""
        if getattr(self, "remote_memory", None) is not None:
            self._pilot_direct.clear()
            await super().terminate()
            return
        pending = [t for t in self._bg_tasks if not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            logger.info(f"[Cyrene Memory] 已取消 {len(pending)} 个后台任务")
        self._bg_tasks.clear()
        self._qvec_cache.clear()
        if getattr(self, "commitments", None) is not None:
            try:
                self.commitments.close()
            except Exception as e:
                logger.warning(f"[Cyrene Memory] 关闭承诺入口失败: {e}")
            self.commitments = None
        if getattr(self, "_pilot_direct", None):
            self._pilot_direct.clear()
        if getattr(self, "private_pilot", None) is not None:
            try:
                self.private_pilot.close()
            except Exception:
                pass
        if getattr(self, "core_shadow", None) is not None:
            try:
                self.core_shadow.close()
            except Exception:
                pass
        try:
            await super().terminate()
        except Exception:
            pass

    def _extract_tokens(self, text: str):
        """从当前输入里粗提关键词：去标点、去单字、去重，保留 2 字以上"""
        import re
        if not text:
            return []
        # 中英文混切：中文按字，英文数字按词
        raw = re.findall(r"[a-zA-Z0-9_\-]{2,}|[\u4e00-\u9fa5]{2,}", text)
        stop = {"什么", "怎么", "这个", "那个", "现在", "可以", "今天", "明天", "我们", "你们", "他们", "如何", "是不是"}
        seen, out = set(), []
        for t in raw:
            t = t.strip().lower()
            if t and t not in stop and t not in seen:
                seen.add(t)
                out.append(t)
        return out[:8]

    @staticmethod
    def _freshness(last_used_at, halflife_days: float) -> float:
        """P3 久不用渐淡：返回 0.30~1.00 的权重系数。

        刻意留 0.3 的地板 —— 再久不用也只是在排序里沉下去，
        权重永不为 0，所以强相关话题出现时它仍然能被召回。
        不做物理删除，只让它安静地待着。
        """
        if not last_used_at:
            return 1.0
        try:
            age_days = max(0.0, (time.time() - float(last_used_at)) / 86400.0)
        except Exception:
            return 1.0
        return 0.30 + 0.70 * (0.5 ** (age_days / float(halflife_days)))

    async def _recall_l2(self, user_id: str, query: str, event=None):
        """混合召回：关键词 + 向量语义"""
        import json, urllib.request
        tokens = self._extract_tokens(query)
        cand_sim = {}

        # 1. 向量语义检索
        vec_hits = []
        if getattr(self, 'embedder', None) and self.embedder.enabled and query:
            try:
                q_vec = await self._query_vector(query)
                if not q_vec:
                    raise RuntimeError("query embedding empty")
                
                all_embs = self.storage.get_all_embeddings('l2')
                scored = []
                for rid, blob in all_embs.items():
                    sim = cosine_similarity(q_vec, blob_to_vector(blob))
                    if sim > 0.4:
                        scored.append((rid, sim))
                scored.sort(key=lambda x: x[1], reverse=True)
                # P3：多留几个候选，给渐淡重排腾挪空间
                for rid, sim in scored[:8]:
                    cand_sim[rid] = sim
                vec_hits = list(cand_sim.keys())
            except Exception as e:
                logger.warning(f"[Cyrene Memory] 向量检索失败: {e}")

        conn = self.storage._conn()
        conn.row_factory = sqlite3.Row
        try:
            rows = []
            # 如果向量命中了，优先返回
            if vec_hits:
                ph = ','.join('?' * len(vec_hits))
                rows = conn.execute(f"SELECT * FROM l2_events WHERE user_id = ? AND id IN ({ph})",
                                [user_id] + list(vec_hits)).fetchall()

            # 如果向量没命中，回退到关键词逻辑
            if not rows:
                # Level 1
                if tokens:
                    where = " AND ".join(["(content LIKE ? OR tags LIKE ?)"] * len(tokens))
                    params = []
                    for t in tokens:
                        params.extend([f"%{t}%", f"%{t}%"])
                    rows = conn.execute(
                        f"SELECT * FROM l2_events WHERE user_id = ? AND {where} ORDER BY importance DESC LIMIT 5",
                        [user_id] + params
                    ).fetchall()

                # Level 2
                if not rows and len(tokens) >= 2:
                    where = " OR ".join(["(content LIKE ? OR tags LIKE ?)"] * len(tokens))
                    params = []
                    for t in tokens:
                        params.extend([f"%{t}%", f"%{t}%"])
                    candidates = conn.execute(
                        f"SELECT * FROM l2_events WHERE user_id = ? AND ({where}) ORDER BY importance DESC LIMIT 20",
                        [user_id] + params
                    ).fetchall()
                    filtered = []
                    for r in candidates:
                        haystack = ((r["content"] or "") + " " + (r["tags"] or "")).lower()
                        hit = sum(1 for t in tokens if t in haystack)
                        if hit >= 2:
                            filtered.append(dict(r))
                    rows = filtered[:5]

                # Level 3
                if not rows:
                    rows = conn.execute(
                        "SELECT * FROM l2_events WHERE user_id = ? AND importance >= 0.5 ORDER BY created_at DESC LIMIT 3",
                        (user_id,)
                    ).fetchall()

            # P3：语义相关度 × 新鲜度（L2 半衰期 45 天，比 L1 宽容得多）
            final = [dict(r) for r in rows]
            if final:
                for d in final:
                    base = cand_sim.get(d.get('id'), 0.40)
                    d['_score'] = base * self._freshness(d.get('last_used_at'), 45.0)
                final.sort(key=lambda x: -x['_score'])
                used_ids = [x['id'] for x in final[:5]]
                if used_ids:
                    try:
                        conn.execute(
                            f"UPDATE l2_events SET last_used_at = ?, "
                            f"use_count = COALESCE(use_count, 0) + 1 "
                            f"WHERE id IN ({','.join('?' * len(used_ids))})",
                            [time.time()] + used_ids
                        )
                        conn.commit()
                        logger.info("[Cyrene Memory] L2 渐淡重排 " + " | ".join(
                            f"{str(x.get('content'))[:14]}={x['_score']:.3f}" for x in final[:3]))
                    except Exception as e:
                        logger.warning(f"[Cyrene Memory] L2 使用痕迹回写失败: {e}")
            self._shadow_compare(event, query, final)
            return final
        finally:
            conn.close()

    @staticmethod
    def _normalize_actor(value):
        """把宿主 sender id 规范成字符串；布尔值不算 actor。"""
        if isinstance(value, bool):
            return ""
        if isinstance(value, int):
            return str(value)
        if isinstance(value, str):
            return value.strip()
        return ""

    async def _private_recall_plan(self, event, query: str):
        """把可信事件交给 pilot；异常或跳过都返回 None，让老链路继续。"""
        pilot = getattr(self, "private_pilot", None)
        if pilot is None:
            return None
        message = self._shadow_message_from_event(event, query)
        if message is None:
            try:
                pilot.record_skip("event_fields")
            except Exception:
                pass
            logger.info("[Cyrene Memory] Core 回忆接线跳过 reason=event_fields")
            return None
        try:
            plan = await pilot.plan(message)
        except Exception as e:  # noqa: BLE001 - 接线失败不能影响原回复
            logger.warning(
                "[Cyrene Memory] Core 回忆接线异常，回退老链路: %s",
                type(e).__name__,
            )
            return None
        if plan is None:
            return None
        return message, plan

    @staticmethod
    def _pilot_direct_prompt(text: str, original) -> str:
        directive = (
            "【Core 回忆策略 · 授权私聊｜直出】\n"
            "本轮直接采用以下渲染文本回复，不要扩写、不要补充未列出的记忆：\n"
            f"{text}\n"
            "【以上为唯一允许的回复内容】"
        )
        if isinstance(original, str) and original:
            return directive + "\n\n" + original
        return directive

    def _shadow_message_from_event(self, event, query: str):
        """把可信 AstrBot 事件字段整理成适配器要的映射。

        身份、会话和连接实例命名空间全部取自事件对象，query 用插件本轮实际
        使用的检索词，保证 diff 两边问的是同一个问题。这里只做类型规范化，
        不在这里丢弃分支：缺字段、非私聊、缺命名空间等由 CoreShadow 预检
        统一计数，且计数原因是固定字符串，不含原始 actor、查询或正文。
        """
        if event is None:
            return None
        try:
            raw_actor = event.get_sender_id()
            if not raw_actor:
                # AstrBot 的 get_sender_id() 只在 user_id 是 str 时返回；整数
                # actor 会得到空串。回读原始 sender.user_id，交给统一规范化。
                sender = getattr(getattr(event, "message_obj", None), "sender", None)
                raw_actor = getattr(sender, "user_id", None)
            sender_id = self._normalize_actor(raw_actor)
            session_id = event.get_session_id()
            session_id = "" if session_id is None else str(session_id)
            sender_name = event.get_sender_name()
            sender_name = "" if sender_name is None else str(sender_name)
            namespace = event.get_platform_id()
            namespace = "" if namespace is None else str(namespace)
            message_type = event.get_message_type()
            message_type = getattr(message_type, "value", message_type)
            message_type = "" if message_type is None else str(message_type)
        except Exception:
            return None
        try:
            timestamp = event.message_obj.timestamp
        except Exception:
            timestamp = None
        if timestamp is None:
            timestamp = time.time()
        return {
            "session_id": session_id,
            "sender_id": sender_id,
            "sender_name": sender_name,
            "content": query or "",
            "timestamp": timestamp,
            "message_type": message_type,
            "host_namespace": namespace,
        }

    def _shadow_compare(self, event, query: str, legacy_rows) -> None:
        """Core 影子对照：只记日志，永不抛、永不改 final。

        事件上下文只在这里从可信对象读取；CoreShadow 在打开 Runtime 之前
        完成私聊、命名空间、授权身份和开关状态预检并计数。
        """
        shadow = getattr(self, "core_shadow", None)
        if shadow is None:
            return None
        try:
            message = self._shadow_message_from_event(event, query)
            if message is None:
                self._log_shadow_skip("event_fields")
                return None
            texts = []
            for row in legacy_rows or []:
                try:
                    texts.append(str(row["content"]))
                except Exception:
                    continue
            return shadow.compare(message, texts)
        except Exception as e:
            logger.debug("[Cyrene Memory] Core 影子跳过: %s", type(e).__name__)
            return None

    def _log_shadow_skip(self, reason: str) -> None:
        """门禁前的跳过也要留一行：原因固定，不含原值。"""
        logger.info("[Cyrene Memory] Core 影子跳过 reason=%s", reason)

    async def _recall_l1(self, user_id: str, query: str, top: int = 2):
        """L1 工作记忆召回：向量优先，关键词兜底。工作记忆是过程性事实，阈值放宽到 0.35

        P3 改动：算出候选后不再直接截断，而是用「语义相关度 × 新鲜度」重排。
        久没被用到的条目会往下沉，但权重有 0.3 的地板，永远不会被剔除。
        """
        if not query:
            return []
        tokens = self._extract_tokens(query)
        cand_sim = {}
        if getattr(self, 'embedder', None) and self.embedder.enabled:
            try:
                q_vec = await self._query_vector(query)
                if q_vec:
                    all_embs = self.storage.get_all_embeddings('l1')
                    scored = []
                    for rid, blob in all_embs.items():
                        sim = cosine_similarity(q_vec, blob_to_vector(blob))
                        if sim > 0.35:
                            scored.append((rid, sim))
                    scored.sort(key=lambda x: x[1], reverse=True)
                    for rid, sim in scored[:top + 6]:
                        cand_sim[rid] = sim
                    logger.info(f"[Cyrene Memory] L1 召回 向量命中 {len(cand_sim)}/{len(all_embs)} 条")
            except Exception as e:
                logger.warning(f"[Cyrene Memory] L1 向量检索失败: {e}")

        conn = self.storage._conn()
        conn.row_factory = sqlite3.Row
        try:
            rows = []
            if cand_sim:
                ph = ','.join('?' * len(cand_sim))
                rows = conn.execute(
                    f"SELECT id, key, value, last_used_at, use_count FROM l1_working "
                    f"WHERE user_id = ? AND id IN ({ph})",
                    [user_id] + list(cand_sim.keys())
                ).fetchall()
            if not rows and tokens:
                where = " OR ".join(["(key LIKE ? OR value LIKE ?)"] * len(tokens))
                params = []
                for t in tokens:
                    params.extend([f"%{t}%", f"%{t}%"])
                rows = conn.execute(
                    f"SELECT id, key, value, last_used_at, use_count FROM l1_working "
                    f"WHERE user_id = ? AND ({where}) LIMIT ?",
                    [user_id] + params + [top + 4]
                ).fetchall()

            out = []
            for r in rows:
                d = dict(r)
                base = cand_sim.get(d['id'])
                if base is None:
                    base = 0.40
                d['_score'] = base * self._freshness(d.get('last_used_at'), 7.0)
                out.append(d)
            out.sort(key=lambda r: (1 if str(r.get('key', '')).startswith('[L0降级]') else 0,
                                    -r['_score']))
            picked = out[:top]

            used_ids = [r['id'] for r in picked]
            if used_ids:
                now = time.time()
                conn.execute(
                    f"UPDATE l1_working SET last_used_at = ?, use_count = COALESCE(use_count, 0) + 1 "
                    f"WHERE id IN ({','.join('?' * len(used_ids))})",
                    [now] + used_ids
                )
                conn.commit()
                logger.info("[Cyrene Memory] L1 渐淡重排 " + " | ".join(
                    f"{str(x['key'])[:16]}={x['_score']:.3f}" for x in picked))
            return picked
        finally:
            conn.close()


    _SYSTEM_WAKE_MARKERS = (
        "[CronJob]",
        "【重要】结论必须",
        "结论必须用 send_message_to_user",
        # cron note 里的指令关键词：用户不会在聊天里说出工具名，几乎零误伤
        "send_message_to_user",
        "send_message_to_user(",
        "步骤：①",
        "本轮由定时任务",
        "定时任务触发",
        # cron 收尾时 persist_agent_history 写进历史的总结前缀
        "I finished this job, here is the result",
    )

    def _is_cron_event(self, event: AstrMessageEvent) -> bool:
        """按事件来源判断是否为 cron 定时任务唤醒——比猜关键词可靠得多。

        AstrBot 的 cron 会用 CronMessageEvent 构造合成事件：
          · platform_meta.name == "cron"
          · _extras 里带 "cron_job"
        只要命中任一条，这轮就一定不是他说的话，与正文长什么样无关。
        """
        try:
            name = (event.get_platform_name() or "").lower()
            if name == "cron":
                return True
        except Exception:
            pass
        try:
            pm = getattr(event, "platform_meta", None)
            if pm is not None and (getattr(pm, "name", "") or "").lower() == "cron":
                return True
        except Exception:
            pass
        try:
            extras = getattr(event, "_extras", None)
            if isinstance(extras, dict) and "cron_job" in extras:
                return True
        except Exception:
            pass
        return False

    def _is_system_wake(self, text: str) -> bool:
        """识别 cron 定时任务注入的文本。这类内容不是他说的话，
        喂进反思器只会提炼出「用户调整了阈值」这种流水账，必须在入口拦住。"""
        if not text:
            return False
        head = text[:300]
        return any(m in head for m in self._SYSTEM_WAKE_MARKERS)

    def _is_private_chat(self, event: AstrMessageEvent) -> bool:
        """只对私聊注入，避免污染群聊"""
        try:
            umo = getattr(event, "unified_msg_origin", "") or ""
            if "GroupMessage" in umo or ":group:" in umo.lower():
                return False
            if "FriendMessage" in umo or "private" in umo.lower():
                return True
        except Exception:
            pass
        try:
            mt = event.get_message_type()
            s = str(mt).lower()
            if "group" in s:
                return False
            if "friend" in s or "private" in s:
                return True
        except Exception:
            pass
        return False

    async def _build_memory_block(self, user_id: str, query: str = "", event=None) -> str:
        header = (
            "【系统注入的记忆上下文】\n"
            "以下内容是背景参考，帮助你知道对方是谁、在意什么。\n"
            "使用规则：\n"
            "1. 自然地运用这些信息，不要主动复述、不要暴露\"我有一份记忆清单\"。\n"
            "2. 只在与当前对话相关时才使用；不相关就忽略。\n"
            "3. 标记为[群聊]的信息来自群聊场景，不要当作私聊原话引用。\n"
            "【强制记忆规则】在回复的同时，必须审视本轮对话：\n"
            "- 【L1 冲突检查】：如果发现新的技术事实与上述 L1 冲突（如路径变化），必须使用 cyrene_update_working_memory，填写 old_key 进行覆盖融合！\n"
            "- 如果用户透露了长期偏好、习惯、身份，【必须调用】cyrene_update_profile。\n"
            "- 如果用户完成了某事、发生了情绪波动，【必须调用】cyrene_record_event。\n"
            "- 接续已有项目时，必要时用 cyrene_search 的 tasks 范围查交接；确认有进展后沿用原项目标题，用 cyrene_update_task 更新。\n"
            "- 新的复杂排查、开发或配置任务用 cyrene_update_task 记录。\n"
            "请静默调用工具，不要在回复中提及。\n"
        )
        budget = max(self.max_chars - len(header), 240)
        remaining = [budget]

        def take(lines_in, share):
            """按总预算的 share 比例取材，且不超过剩余预算。返回保留下来的行"""
            quota = min(max(int(budget * share), 80), remaining[0])
            out, used = [], 0
            for ln in lines_in:
                if used + len(ln) + 1 > quota:
                    break
                out.append(ln)
                used += len(ln) + 1
            remaining[0] -= used
            return out

        parts = []
        l0_spill = []    # 未进块的 L0 浮动条目
        ident_spill = []  # 未进块的 identity 条目（恒定身份优先回收）

        # 1. 任务黑板（最高优先级，15%）
        matching_tasks = recall_tasks(self.storage, user_id, query)
        display_tasks = matching_tasks or self.storage.get_active_tasks(user_id, limit=3)
        if display_tasks:
            ls = ["### 相关项目交接" if matching_tasks else "### 当前挂起的核心任务"]
            for t in display_tasks:
                ls.append(f"- [{t['status'].upper()}] {t['title']}：{t['summary']}")
            kept = take(ls, 0.15)
            if len(kept) > 1:
                parts.append("\n".join(kept))

        # 2. 关系状态（6%）
        rel = self.storage.get_relationship(user_id)
        if rel:
            kept = take([f"### 关系状态\n- 当前阶段：{rel['stage']}\n- 近期氛围：{rel['recent_mood']}"], 0.06)
            if kept:
                parts.append(kept[0])

        # 3. 骨架层：identity 类永远在场，不参与排序（通常极短）
        # 4. 浮现层：其余 L0 按与当前话题的相关度排序后填充
        if self.inject_l0:
            l0 = self.storage.get_l0(user_id)
            if l0:
                ident = sorted(
                    [r for r in l0 if r['category'] == 'identity'],
                    key=lambda r: r['key']
                )
                if ident:
                    ls = ["### 关于他（恒定）"]
                    for r in ident:
                        ls.append(f"- {r['key']}: {r['value']}")
                    kept = take(ls, 0.08)
                    if len(kept) > 1:
                        parts.append("\n".join(kept))
                    ident_spill = ls[len(kept):]

                floating = [r for r in l0 if r['category'] != 'identity']
                if floating:
                    # 固定顺序注入：不参与相关度排序，保证每轮注入块逐字一致
                    # → 保护 LLM 前缀缓存（DeepSeek cache hit 依赖完全一致的前缀）
                    _cat_order = {'preference': 0, 'relationship': 1, 'environment': 2}
                    ranked = sorted(
                        floating,
                        key=lambda r: (_cat_order.get(r['category'], 9), r['key'])
                    )
                    ls = ["### 长期记忆（恒定画像）"]
                    for r in ranked:
                        ls.append(f"- [{r['category']}] {r['key']}: {r['value']}")
                    kept = take(ls, 0.30)
                    if len(kept) > 1:
                        parts.append("\n".join(kept))
                    l0_spill = []  # 故意丢弃未进块的浮动条目：跨轮补齐会破坏前缀稳定性

        # 3.5 L1 工作记忆（12%，向量召回）——这部分原来 100% 只写不读
        if getattr(self, 'inject_l1', True):
            try:
                l1 = await self._recall_l1(user_id, query, top=2)
                if l1:
                    ls = ["### 工作记忆（最近在做的事）"]
                    for r in l1:
                        ls.append(f"- {r['key']}: {r['value']}")
                    kept = take(ls, 0.10)
                    if len(kept) > 1:
                        parts.append("\n".join(kept))
            except Exception as e:
                logger.warning(f"[Cyrene Memory] L1 召回段失败: {e}")


        # 3.7 原文证据（召回融合，13%，最多 3 条）
        # 这是第四层的落点：event_stream 原文与 auto_facts 专名第一次真正进入注入。
        if getattr(self, 'inject_recall', True) and query:
            try:
                qvec = None
                if getattr(self, 'embedder', None) and getattr(self.embedder, 'enabled', False):
                    try:
                        qvec = await self._query_vector(query)
                    except Exception as e:
                        logger.warning(f"[Cyrene Memory] 召回段取查询向量失败，退化为纯关键词: {e}")
                hits = recall_evidence(self.storage, user_id, query, limit=8, query_vector=qvec)
                ev = [h for h in hits if h['source'] in ('event', 'fact')][:3]
                if ev:
                    ls = ["### 相关原文（召回证据）"]
                    for h in ev:
                        body = " ".join((h['text'] or "").split())
                        ls.append(f"- [{h['ref']}] {body[:260]}")
                    kept = take(ls, 0.13)
                    if len(kept) > 1:
                        parts.append("\n".join(kept))
                        logger.info("[Cyrene Memory] 召回段命中 %d 条：%s",
                                    len(ev), ", ".join(h['ref'] for h in ev))
            except Exception as e:
                logger.warning(f"[Cyrene Memory] 召回段失败: {e}")

        # 4. L2 相关事件（14%，最多 3 条）
        if self.inject_l2:
            l2 = await self._recall_l2(user_id, query, event=event)
            if l2:
                ls = ["### L2 长期事件（相关）"]
                for r in l2[:3]:
                    note = (r.get("emotion_note") or "").strip().strip("（）()　 ")
                    if not note:
                        senti = r.get("sentiment") or "neutral"
                        if senti == "positive":
                            note = "他当时心情不错"
                        elif senti == "negative":
                            note = "他当时情绪不太好"
                    tag = f"（{note}）" if note else ""
                    ls.append(f"- {r['content']}{tag}")
                kept = take(ls, 0.14)
                if len(kept) > 1:
                    parts.append("\n".join(kept))

        # 5. LivingMemory 只读补充（7%）
        if self.inject_lm:
            try:
                memories = self.reader.read_memories(limit=5, min_importance=0.5)
                if memories:
                    cutoff = ""
                    try:
                        cutoff = self.reader.self_cutoff()
                    except Exception:
                        pass
                    head = "### 历史记忆（旧归档·只读·早于本地）"
                    if cutoff:
                        head += f"｜本人截止 {cutoff}"
                    ls = [head]
                    for m in memories:
                        tag = " [群聊提及·非本人发言]" if "global" in m["session_id"] else ""
                        ls.append(f"- [{m.get('date', '未知日期')}]{tag} {m['content']}")
                    kept = take(ls, 0.05)
                    if len(kept) > 1:
                        parts.append("\n".join(kept))
            except Exception as e:
                logger.warning(f"[Cyrene Memory] 读取 LivingMemory 失败: {e}")

        # 6. 余量回收：严格限流 —— 最多 3 条、300 字符。
        # 过去的「吃满预算」会让注入块每轮长度浮动，进而破坏前缀缓存，故收紧。
        spill_all = (ident_spill + l0_spill)[:3]
        if spill_all and remaining[0] > 100:
            extra, cap = [], 300
            for ln in spill_all:
                cost = len(ln) + 1
                if cost > min(remaining[0] - 40, cap):
                    break
                extra.append(ln)
                remaining[0] -= cost
                cap -= cost
                if cap <= 0:
                    break
            if extra:
                parts.append("### 长期记忆（补充）\n" + "\n".join(extra))

        if not parts:
            return ""

        body = "\n\n".join(parts)
        block = header + "\n" + body + "\n【记忆上下文结束】"
        if len(block) > self.max_chars:
            cut = block.rfind("\n", 0, self.max_chars)
            if cut < self.max_chars * 0.6:
                cut = self.max_chars
            block = block[:cut] + "\n【记忆上下文已截断】"
        logger.info(f"[Cyrene Memory] 注入块 {len(block)}/{self.max_chars} 字符，剩余预算 {remaining[0]}")
        return block

    # ---------- 命令 ----------
    @filter.command("cyrene_status")
    @via_memory_service()
    async def cyrene_status(self, event: AstrMessageEvent):
        compat = self.config.get("livingmemory_compat", {})
        inj = self.config.get("memory_injection", {})
        yield event.plain_result(
            "【Cyrene Memory 状态】\n"
            f"兼容层: {compat.get('enabled', True)}\n"
            f"UMO 数: {len(self.reader.umos)}\n"
            f"别名数: {len(self.reader.aliases)}\n"
            f"群聊模式: {self.reader.group_pattern}\n"
            f"注入启用: {inj.get('enabled', True)}\n"
            f"注入上限: {inj.get('max_chars', 3500)} 字符"
        )

    @filter.command("cyrene_recall")
    @via_memory_service()
    async def cyrene_recall(self, event: AstrMessageEvent):
        msg = event.message_str.strip()
        parts = msg.split(maxsplit=1)
        keyword = parts[1].strip() if len(parts) > 1 else ""
        memories = self.reader.read_memories(limit=10, keyword=keyword)
        yield event.plain_result(self.reader.format_for_prompt(memories, keyword))

    @filter.command("cyrene_remember")
    @via_memory_service()
    async def cyrene_remember(self, event: AstrMessageEvent):
        msg = event.message_str.strip()
        parts = msg.split(maxsplit=1)
        if len(parts) < 2:
            yield event.plain_result("用法: /cyrene_remember 分类|键|值")
            return
        seg = [s.strip() for s in parts[1].split("|")]
        if len(seg) != 3:
            yield event.plain_result("格式错误，应为: 分类|键|值")
            return
        category, key, value = seg
        user_id = event.get_sender_id()
        self.storage.upsert_l0(user_id, category, key, value)
        yield event.plain_result(f"已写入 L0: [{category}] {key} = {value}")

    @filter.command("cyrene_profile")
    @via_memory_service()
    async def cyrene_profile(self, event: AstrMessageEvent):
        user_id = event.get_sender_id()
        rows = self.storage.get_l0(user_id)
        if not rows:
            yield event.plain_result("L0 画像为空。")
            return
        lines = [f"【L0 画像】user={user_id}"]
        for r in rows:
            lines.append(f"- [{r['category']}] {r['key']} = {r['value']}")
        yield event.plain_result("\n".join(lines))

    @filter.on_llm_response()
    async def on_llm_response(self, event: AstrMessageEvent, response: LLMResponse):
        """每轮 LLM 回复后写入 L1 工作记忆（仅私聊，非命令）"""
        # 澄清/留白先覆盖成策略渲染，后续落库也记实际回复。
        self._apply_pilot_direct_response(event, response)
        if getattr(self, "remote_memory", None) is not None:
            await self._record_remote_response(event, getattr(response, "completion_text", ""))
            return
        if not self.inject_enabled:
            return
        if not self._is_private_chat(event):
            return

        user_id = event.get_sender_id()
        if not user_id:
            return

        user_text = (event.message_str or "").strip()
        if not user_text or user_text.startswith("/"):
            return

        assistant_text = ""
        try:
            assistant_text = (response.completion_text or "").strip()
        except Exception:
            pass

        # 系统唤醒轮次（cron 定时任务）不是真实对话：不写原料，也不触发反思
        if (self._is_cron_event(event)
                or self._is_system_wake(user_text)
                or self._is_system_wake(assistant_text)):
            logger.info("[Cyrene Memory] 跳过系统唤醒轮次（来源=cron 或 命中唤醒标记），不写入反思原料")
            return

        session = ""
        try:
            session = event.unified_msg_origin or ""
        except Exception:
            pass

        try:
            self.storage.append_raw_log(user_id, "user", user_text)
            if assistant_text:
                self.storage.append_raw_log(user_id, "assistant", assistant_text)

            # 第二层：事件流（只追加，供逐字复原）
            try:
                ev_uid = self.storage.append_event("user", user_text, session=session, user_id=user_id)
                ev_aid = None
                if assistant_text:
                    ev_aid = self.storage.append_event("assistant", assistant_text, session=session, user_id=user_id)
                # 第四层：原文向量化（异步，不阻塞本轮回复）
                self._spawn_event_embed(ev_uid, user_text)
                if ev_aid:
                    self._spawn_event_embed(ev_aid, assistant_text)
                # 第三层：确定性抽取（零模型调用，当轮落库）
                self._extract_facts(user_text, "user", session, user_id, ev_uid)
                if assistant_text:
                    self._extract_facts(assistant_text, "assistant", session, user_id, ev_aid)
            except Exception as ev_err:
                logger.warning(f"[Cyrene Memory] 事件流写入失败: {ev_err}")
            
            # 检查是否需要触发后台反思
            refl_cfg = self.config.get("reflection", {})
            if refl_cfg.get("enabled", True):
                trigger_count = refl_cfg.get("trigger_count", 15)
                unreflected = self.storage.get_unreflected_l1(user_id, limit=trigger_count + 5)
                if len(unreflected) >= trigger_count:
                    # 批次先去重再起任务：同一用户同一批原料只跑一次
                    batch_id, claim_state = self.storage.claim_reflection(user_id, unreflected)
                    if batch_id:
                        import asyncio
                        self._track(asyncio.create_task(
                            self._run_reflection(user_id, unreflected, refl_cfg, batch_id=batch_id)
                        ))
                    else:
                        logger.info(f"[Cyrene Memory] 反思跳过：{claim_state}")
        except Exception as e:
            logger.warning(f"[Cyrene Memory] L1 写入或反思触发失败: {e}")

    # ---------- 第三层：确定性抽取 ----------
    def _extract_facts(self, text: str, role: str, session: str, user_id: str, event_id: int):
        """正则抓带符号的专名，当轮落库；失败只告警，绝不影响主流程。"""
        if not text:
            return
        try:
            from .extractor import extract
            facts = extract(text)
            for kind, value, surface in facts:
                self.storage.add_auto_fact(
                    kind, value, surface=surface, session=session,
                    user_id=user_id, role=role, event_id=event_id,
                )
        except Exception as e:
            logger.warning(f"[Cyrene Memory] 确定性抽取失败: {e}")

    # ---------- 第二层：工具调用入事件流（摘要入库，原文落文件） ----------
    TOOL_EVIDENCE_RETENTION_DAYS = 30

    def _tool_evidence_dir(self):
        base = os.path.join(os.path.dirname(self.storage.db_path), "tool_evidence")
        path = os.path.join(base, time.strftime("%Y%m%d"))
        os.makedirs(path, exist_ok=True)
        return path

    def _cleanup_tool_evidence(self, force: bool = False) -> int:
        """按日期目录清理工具原文，保留 30 天；每小时最多检查一次。"""
        now = time.time()
        if not force and now - getattr(self, "_last_evidence_cleanup", 0) < 3600:
            return 0
        self._last_evidence_cleanup = now
        base = os.path.join(os.path.dirname(self.storage.db_path), "tool_evidence")
        if not os.path.isdir(base):
            return 0
        cutoff = time.strftime(
            "%Y%m%d", time.localtime(now - self.TOOL_EVIDENCE_RETENTION_DAYS * 86400)
        )
        removed = 0
        for name in os.listdir(base):
            path = os.path.join(base, name)
            if not (os.path.isdir(path) and len(name) == 8 and name.isdigit()):
                continue
            if name < cutoff:
                try:
                    import shutil
                    shutil.rmtree(path)
                    removed += 1
                except Exception as e:
                    logger.warning(f"[Cyrene Memory] 清理工具原文失败 {name}: {e}")
        if removed:
            logger.info(
                f"[Cyrene Memory] 已清理 {removed} 个过期工具原文目录"
                f"（保留 {self.TOOL_EVIDENCE_RETENTION_DAYS} 天）"
            )
        return removed

    def _dump_tool_raw(self, tool_name: str, raw: str) -> str:
        """把工具输出原文写到文件，返回路径指针。"""
        try:
            self._cleanup_tool_evidence()
            fname = f"{int(time.time() * 1000)}_{str(tool_name)[:40]}.txt"
            fp = os.path.join(self._tool_evidence_dir(), fname)
            with open(fp, "w", encoding="utf-8") as f:
                f.write(raw[:200000])
            return fp
        except Exception as e:
            logger.warning(f"[Cyrene Memory] 工具原文落盘失败: {e}")
            return ""

    @filter.on_llm_tool_respond()
    async def on_tool_respond(self, event: AstrMessageEvent, tool, tool_args, tool_result):
        """每次工具调用结束后记一条事件：库里只放摘要，原文单独落文件。"""
        client = getattr(self, "remote_memory", None)
        if client is not None:
            identity = client.identity(event)
            if identity is not None and not self._is_cron_event(event):
                name = getattr(tool, "name", None) or getattr(tool, "func_name", None) or "tool"
                output = getattr(tool_result, "content", "") or ""
                if isinstance(output, list):
                    output = "\n".join(str(getattr(part, "text", part)) for part in output)
                try:
                    await client.call(
                        identity, "tool_result", name=str(name), arguments=str(tool_args)[:300],
                        output=str(output)[:200000],
                    )
                except MemoryBridgeError:
                    logger.warning("[Cyrene Memory] 工具记录写入未能确认")
            return
        if not self.inject_enabled:
            return
        try:
            if not self._is_private_chat(event):
                return
            if self._is_cron_event(event):
                return

            user_id = event.get_sender_id() or ""
            session = ""
            try:
                session = event.unified_msg_origin or ""
            except Exception:
                pass

            name = str(getattr(tool, "name", None) or getattr(tool, "func_name", None) or "tool")
            try:
                args_txt = json.dumps(tool_args, ensure_ascii=False) if tool_args else ""
            except Exception:
                args_txt = str(tool_args)
            args_txt = args_txt[:300]

            raw_parts = []
            if tool_result is not None:
                content = getattr(tool_result, "content", None)
                if isinstance(content, list):
                    for c in content:
                        t = getattr(c, "text", None)
                        raw_parts.append(t if isinstance(t, str) else str(c))
                elif content:
                    raw_parts.append(str(content))
            raw = "\n".join(raw_parts)

            head = raw.strip().replace("\n", " ")[:80]
            ref = self._dump_tool_raw(name, raw) if raw else ""
            summary = f"[工具] {name} 参数={args_txt} 输出={len(raw)}字 首行={head}"
            self.storage.append_event(
                "tool", summary, session=session, user_id=user_id, kind="tool", ref=ref
            )
        except Exception as e:
            logger.warning(f"[Cyrene Memory] 工具事件写入失败: {e}")

    @filter.command("cyrene_inject_preview")
    @via_memory_service()
    async def cyrene_inject_preview(self, event: AstrMessageEvent):
        """预览当前会注入的记忆块"""
        user_id = event.get_sender_id()
        query = (event.message_str or "").strip()
        block = await self._build_memory_block(user_id, query, event=event)
        if not block:
            yield event.plain_result("当前无可注入内容。")
            return
        yield event.plain_result(block)


    @filter.command("cyrene_facts")
    @via_memory_service()
    async def cyrene_facts(self, event: AstrMessageEvent, kind: str = ""):
        """查看确定性抽取出来的专名（路径/端口/网址/命令/报错/文件/编号）"""
        from .extractor import KIND_LABELS
        kind = (kind or "").strip()
        if kind in KIND_LABELS:
            items = self.storage.get_auto_facts(kind=kind, limit=15)
            if not items:
                yield event.plain_result(f"还没有「{KIND_LABELS[kind]}」类的抽取结果。")
                return
            lines = [f"「{KIND_LABELS[kind]}」出现最多的 15 条"]
            for it in items:
                lines.append(f"· {it['value']} — {it['hits']} 次")
            yield event.plain_result("\n".join(lines))
            return
        counts = self.storage.count_auto_facts()
        total = sum(counts.values())
        if not total:
            yield event.plain_result("事件流里还没抽到任何专名。")
            return
        lines = [f"确定性抽取库共 {total} 条去重事实"]
        for k, n in counts.items():
            lines.append(f"· {KIND_LABELS.get(k, k)} — {n}")
        lines.append("")
        lines.append("看某一类：/cyrene_facts 加类型名")
        lines.append("path 路径 · url 网址 · ip · port 端口 · error 报错 · cmd 命令 · file 文件 · id 编号")
        yield event.plain_result("\n".join(lines))

    @filter.llm_tool(name="cyrene_update_profile")
    @via_memory_service(tool=True)
    async def cyrene_update_profile(self, event: AstrMessageEvent,
                                     category: str, key: str, value: str):
        '''更新"用户本人"的核心画像（L0）或关系状态。
        你的职责是提炼【长期的、静态的、未来每次对话都可能用到的事实】，作为常驻背景。

        **分类指南**：
        1. identity/preference/taboo/relationship：记录用户的性格、称呼、禁忌、关系状态。
        2. environment：**工程基建字典**。记录项目的绝对路径、容器的名称、IP 地址、端口号、API Key 等环境事实。

        **严格约束**：
        - **单条 value 要简短**：上限 environment 120 字，identity/preference/relationship 300 字，taboo 200 字。超过上限或含两段以上换行的内容会被自动降级到 L1 工作记忆，无法进入 L0。确实要写长内容时，改用 cyrene_update_working_memory。
        - environment 必须写成极其简练的【键值对】事实。
        - 绝不要把流水账写进 L0，只提取不变的客观事实。
        - **如何修正旧事实**：当你发现旧事实发生变更（如 IP 变了、路径改了），**必须使用完全相同的 key 再次调用本工具**。系统底层会自动覆盖旧值，不要新建一个似是而非的 key。

        Args:
            category (string): 分类，从 identity/preference/taboo/relationship/environment 中选一个
            key (string): 简短键名，例如 "用户称呼"、"网关IP"、"C项目路径"
            value (string): 具体值，用简洁的自然语言描述
        '''
        user_id = event.get_sender_id()
        if not user_id:
            yield "无法识别用户，未写入。"
            return

        value = (value or "").strip()
        if not value:
            yield "值为空，未写入。"
            return
        # 硬性守卫：L0 只装静态短事实，超长内容一律降级到 L1，防止分级模糊
        LIMITS = {"environment": 120, "identity": 300, "preference": 300,
                  "relationship": 300, "taboo": 200}
        reason = None
        if category not in LIMITS:
            reason = f"未知类目 {category}"
        elif value.count("\n") >= 2:
            reason = "含多段落（L1 特征）"
        elif len(value) > LIMITS[category]:
            reason = f"{len(value)}字 超过 {category} 上限 {LIMITS[category]}"

        if reason:
            _rid = self.storage.upsert_l1_working(user_id, f"[L0降级]{key}", value)
            self._spawn_l1_embed(_rid, f"[L0降级]{key}", value)
            logger.info(f"[Cyrene Memory] L0 拒收({reason})，降级至 L1: {key}")
            yield f"超出 L0 画像分级标准（{reason}），已存入 L1 工作记忆：{key}"
            return

        rid = self.storage.upsert_l0(user_id, category, key, value)
        logger.info(f"[Cyrene Memory] L0 自动写入: user={user_id} [{category}] {key} = {value}")
        if rid and getattr(self, 'embedder', None):
            import asyncio
            self._track(asyncio.create_task(self._async_embed_and_save(rid, 'l0', f"{key}: {value}")))
        yield f"已记录 L0：{category}/{key}"

    @filter.command("cyrene_l0_clear")
    @via_memory_service()
    async def cyrene_l0_clear(self, event: AstrMessageEvent):
        """清空当前用户的 L0 画像（仅用于调试）"""
        user_id = event.get_sender_id()
        import sqlite3
        conn = self.storage._conn()
        try:
            conn.execute("DELETE FROM l0_profile WHERE user_id = ?", (user_id,))
            conn.commit()
            yield event.plain_result(f"已清空 L0: user={user_id}")
        finally:
            conn.close()


    @filter.command("cyrene_webui")
    @via_memory_service()
    async def cyrene_webui(self, event: AstrMessageEvent):
        """提示 WebUI 页面访问路径"""
        if not getattr(self, "page_api", None):
            yield event.plain_result("页面 API 未注册（AstrBot 版本不支持或注册失败）。")
            return
        yield event.plain_result(
            "Cyrene Memory 页面已挂载。\n"
            "入口：AstrBot 后台 → 插件 → astrbot_plugin_cyrene_memory → 页面/dashboard\n"
            "API 前缀：/astrbot_plugin_cyrene_memory/page"
        )


    @filter.command("cyrene_l1_clear")
    @via_memory_service()
    async def cyrene_l1_clear(self, event: AstrMessageEvent):
        """清空当前用户的 L1（调试用）"""
        import sqlite3
        user_id = event.get_sender_id()
        conn = self.storage._conn()
        try:
            n = conn.execute("DELETE FROM l1_working WHERE user_id = ?", (user_id,)).rowcount
            conn.commit()
            yield event.plain_result(f"已清空 L1: user={user_id}, 删除 {n} 条")
        finally:
            conn.close()


    async def _find_duplicate_l2(self, user_id: str, content: str, precomputed_vec=None):
        """写入前查重：返回相似度最高的既有 L2 条目（仅当超过阈值 0.80）。

        阈值依据（qwen3-embedding:0.6b 实测）：
          同事件不同表述   0.849 / 0.700
          不同事件同领域   上限 0.737
          无关内容         0.34 ~ 0.37
        0.80 落在 0.737~0.849 安全区中央，既抓得住换说法的重复，
        又不会把相邻事件误合并。
        """
        if not self.embedder.enabled:
            return None
        vec = precomputed_vec or await self.embedder.get_embedding(content)
        if not vec:
            return None
        conn = self.storage._conn()
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute("""
                SELECT e.record_id AS rid, e.vector AS vec, l.content AS content
                  FROM embeddings e
                  JOIN l2_events l ON l.id = e.record_id
                 WHERE e.record_type = 'l2' AND l.user_id = ?
            """, (user_id,)).fetchall()
        finally:
            conn.close()
        best = None
        for r in rows:
            s = cosine_similarity(blob_to_vector(r["vec"]), vec)
            if best is None or s > best["score"]:
                best = {"id": r["rid"], "content": r["content"], "score": s}
        if best and best["score"] >= 0.80:
            return best
        return None

    async def _find_similar_l1(self, user_id: str, key: str, value: str):
        """写入前撞库：找语义相近但 key 不同的既有 L1 条目（阈值 0.85）。

        只用于提示，不自动合并 —— 两条 L1 可能是同一件事的不同阶段
        （比如「当前报错」和「已解决的报错」），都该留着。
        阈值比 L2 的 0.80 更严：L1 条目本身就是短事实，容易互相误伤。
        """
        if not getattr(self, "embedder", None) or not getattr(self.embedder, "enabled", False):
            return None
        try:
            vec = await self.embedder.get_embedding(f"{key}: {value}")
        except Exception as e:
            logger.warning(f"[Cyrene Memory] L1 撞库向量化失败: {e}")
            return None
        if not vec:
            return None
        conn = self.storage._conn()
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute("""
                SELECT e.record_id AS rid, e.vector AS vec, l.key AS key, l.value AS value
                  FROM embeddings e
                  JOIN l1_working l ON l.id = e.record_id
                 WHERE e.record_type = 'l1' AND l.user_id = ? AND l.key != ?
            """, (user_id, key)).fetchall()
        finally:
            conn.close()
        best = None
        for r in rows:
            sc = cosine_similarity(blob_to_vector(r["vec"]), vec)
            if best is None or sc > best["score"]:
                best = {"key": r["key"], "value": r["value"], "score": sc}
        if best and best["score"] >= 0.85:
            return best
        return None

    @filter.llm_tool(name="cyrene_record_event")
    @via_memory_service(tool=True)
    async def cyrene_record_event(self, event: AstrMessageEvent,
                                   content: str, sentiment: str = "neutral",
                                   tags: str = "", importance: float = 0.5,
                                   emotion_note: str = ""):
        '''记录一条长期事件到 L2（Episodic Memory）。
        只要用户提到了【做成了某件事、遇到了挫折、情绪有明显的起伏】，就可以调用。
        重点记录【这件事对人的意味着什么】以及【他当时的感受】，避免纯技术流水账。

        Args:
            content (string): 一句话事件描述，聚焦于"人和故事"，例如"用户终于解决困扰三天的 bug"
            sentiment (string): 情感倾向，从 positive/neutral/negative 中选
            tags (string): 逗号分隔的标签，如"开发,里程碑"
            importance (float): 重要度 0.0-1.0
            emotion_note (string): 用一句话记录"用户当时是什么心情"，带点画面感，20字以内。
        '''
        user_id = event.get_sender_id()
        if not user_id:
            yield "无法识别用户，未记录。"
            return
        import json
        tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else []
        senti = sentiment if sentiment in ("positive", "neutral", "negative") else "neutral"
        try:
            if isinstance(importance, bool):
                raise ValueError("importance must be numeric")
            numeric_importance = 0.5 if importance == "" else float(importance)
            if not math.isfinite(numeric_importance):
                raise ValueError("importance must be finite")
        except (TypeError, ValueError, OverflowError):
            yield "记忆工具参数无效，重要度需为有效数字。"
            return
        imp = max(0.0, min(1.0, numeric_importance))

        # ---- 语义查重：命中则并入既有条目，不再新增 ----
        try:
            dup = await self._find_duplicate_l2(user_id, content)
        except Exception as e:
            logger.warning(f"[Cyrene Memory] L2 查重异常，按新增处理: {e}")
            dup = None
        if dup:
            self.storage.merge_l2_duplicate(dup["id"], imp)
            logger.info(
                f"[Cyrene Memory] L2 去重合并 score={dup['score']:.3f} 并入#{dup['id']} "
                f"| 新: {content[:36]} | 原: {dup['content'][:36]}"
            )
            if emotion_note:
                self.storage.update_relationship(user_id, recent_mood=emotion_note[:20])
            yield f"已并入既有记忆（相似度 {dup['score']:.2f}）：{dup['content'][:40]}"
            return

        rid = self.storage.append_l2(
            user_id=user_id,
            content=content,
            importance=imp,
            sentiment=senti,
            tags=json.dumps(tag_list, ensure_ascii=False),
            emotion_note=(emotion_note or "").strip()[:40],
        )
        # 新写入的 L2 必须拿到向量，否则下次查重永远抓不到它
        self._spawn_l2_embed(rid, content)
        # 只要有情绪标签，立刻更新近期关系氛围
        if emotion_note:
            self.storage.update_relationship(user_id, recent_mood=emotion_note[:20])
        logger.info(f"[Cyrene Memory] L2 写入: user={user_id} [{senti}] imp={imp} {content}")
        yield f"已记录 L2 事件：{content}"

    @filter.command("cyrene_l2_clear")
    @via_memory_service()
    async def cyrene_l2_clear(self, event: AstrMessageEvent):
        """清空当前用户的 L2（调试用）"""
        import sqlite3
        user_id = event.get_sender_id()
        conn = self.storage._conn()
        try:
            n = conn.execute("DELETE FROM l2_events WHERE user_id = ?", (user_id,)).rowcount
            conn.commit()
            yield event.plain_result(f"已清空 L2: user={user_id}, 删除 {n} 条")
        finally:
            conn.close()

    # ================= 反思引擎 =================
    async def _run_reflection(self, user_id: str, messages: list, config: dict, batch_id: str | None = None):
        """后台异步反思任务"""
        logger.info(f"[Cyrene Memory] 启动后台反思, 用户={user_id}, 消息数={len(messages)}")
        
        text_dump = "\n".join([f"{m['role']}: {m['content']}" for m in messages])
        # 把现有 L0 键名喂给模型：否则它看不见已有事实，必然重复写入
        try:
            _existing = self.storage.get_l0(user_id)
            _keys = sorted({r['key'] for r in _existing}) if _existing else []
        except Exception:
            _keys = []
        _key_block = "\n".join(f"- {k}" for k in _keys) if _keys else "（暂无）"
        prompt = f"""你在维护一份「长期人格记忆」。你要判断的不是「这段对话发生了什么」，而是：这么多条消息里，有没有哪一句，能让人在一年后更懂这个人。

【最重要的一条：默认什么都不写】
l0 默认返回 []。只有当对话里出现了明确的新信息——用户说了自己喜欢什么、做什么工作、有什么习惯、在意什么——才写。
凑数是这里最严重的错误。写进一条假的，比漏掉十条真的糟糕一百倍。绝大多数对话都应该返回空数组，这是正常结果，不是你失败了。

【绝对不写进 l0】
x 系统参数、阈值、字数、条数、端口、版本号、路径 —— 这些是配置，不是人
x 「L0机制充当流水账回收站」这类对工具的评论或吐槽
x 进度、结果、完成情况、本次改了什么
x 你和用户一起干的活本身
x assistant（昔涟）提出的方案、规则、承诺、代码设计 —— 哪怕再好，那也不是关于「他」的事实。只看 user 说了什么。

【可以写进 l0】
v 稳定习惯：习惯先备份再动手 / 偏好实用够用即止
v 身份与环境：大二电子信息学院 / WSL 测试机在 100.64.0.2
v 偏好与忌讳：渲染图一律浅色主题 / 讨厌被反复追问

【关于 l2 —— 记人，不记活】
l2 记的是「这个人身上发生了什么」，不是「你们一起把什么事做完了」。

动笔前先过一道口语检查：
把你写的这句话，换成一个朋友转述给他听，会不会显得很怪？
  不会说：「我朋友提出了重启前任务管理习惯」——这话不像人说的
  会说：「我朋友现在每次重启前，都先设个闹钟叫自己醒」
写到能像后者这样自然讲出口，才算数。

【l2 四条禁令】
x 空洞概括：「考虑调整作息」「状态不太好」「有进步」——没有具体的事，等于没写
x 动作转述：「用户提出了 X」「用户调整了 Y」「完成了 Z」——这是在写会议记录，不是在记人
x 只在这次成立的事：临时决定、一次性操作
x 你做的事：「帮他改好了配置」「给他生成了图」

【l2 怎么写才立得住】至少占住一样：
v 具体的锚：数字、时间、地点、他的原话（「设了 22:30 的闹钟」「跑到第 41 次」）
v 反差或矛盾：明明达标了还去跑 / 嘴上说随便，实际很在意
v 一个关于他的推断：这件事说明他是什么样的人

【对照】
好：「跑满 41 次还去操场——把任务过成了习惯」
好：「早八第一节全程划水，第二节才听明白，课后说要改作息」
差：「用户提出了重启前任务管理习惯」（动作转述）
差：「考虑调整作息」（空洞，等于没写）
差：「插件 bug 修复，报错清零」（这是活，不是人）

【importance 怎么给】
0.9 以上：人生转折、长期关系的建立或破裂
0.7-0.8：能改变你怎么看他的一件事
0.5-0.6：有画面但不算转折的日常
0.3-0.4：琐碎，但至少有具体内容
写不出具体内容就不要写，绝不用 0.5 凑数。

l2 默认返回 []。一条写得好的，胜过三条凑数的。

【判断三问】三条全为「是」才写 l0：
1. 一年后还成立吗？
2. 说的是这个人，还是这次这件事？
3. 跟当前话题无关时，它还有用吗？

【已有长期事实的键名】（不要重复这些；确需修正时用完全相同的 key 覆盖）
{_key_block}

【上限】
l0 最多 2 条，默认 0 条。l2 最多 3 条，默认 0 条。value 控制在 25 汉字以内。

严格按 JSON 输出，不要包 Markdown 代码块。
{{
  "l0": [{{"category": "environment/preference/identity", "key": "简短键名", "value": "具体事实"}}],
  "l2": [{{"content": "事件描述", "sentiment": "positive/negative/neutral", "importance": 0.6}}]
}}
没有内容就返回空数组 [].

对话记录：
{text_dump}
"""
        primary = config.get("primary_provider_id", "")
        fallback = config.get("fallback_provider_id", "")
        max_retries = config.get("max_retries", 3)

        result_text = await self._call_llm_with_retry(prompt, primary, fallback, max_retries)
        if not result_text:
            logger.error("[Cyrene Memory] 反思失败，无法获取模型输出")
            return

        # 解析 JSON 并写入
        import json, re
        try:
            # 提取 JSON 块
            match = re.search(r'\{.*\}', result_text, re.DOTALL)
            if match:
                data = json.loads(match.group(0))
                if "l0" in data:
                    for item in data["l0"][:3]:
                        _k = item.get("key", "未知")
                        _v = item.get("value", "")
                        _c = item.get("category", "preference")
                        # category 白名单：只认四类。脏值（如 "preference/quality"）先尝试归一化，
                        # 归不了的直接丢弃——宁可不写，也不能让非法类别污染 L0。
                        if _c not in ("environment", "preference", "identity", "relationship"):
                            _low = str(_c).lower()
                            if "pref" in _low:
                                _c = "preference"
                            elif "ident" in _low:
                                _c = "identity"
                            elif "env" in _low:
                                _c = "environment"
                            elif "relat" in _low:
                                _c = "relationship"
                            else:
                                logger.info(f"[反思] 非法 category({_c})，已丢弃: {_k}")
                                continue
                        # 双保险：prompt 之外再兜一层，拦掉明显的操作流水账
                        if re.search(r'(结果|本次|这次|进度|覆盖率|总结|完成情况)', _k) or \
                           re.search(r'覆盖率\s*\d+\s*%|\d+\s*条\s*/?\s*\d+\s*字', _v):
                            logger.info(f"[反思] 疑似流水账，已丢弃: {_k} = {_v[:20]}")
                            continue
                        # 硬性拦截：改用与工具路径同一套分类上限，避免同一事实因来源不同而分层不一
                        _lim = {"environment": 120, "identity": 300, "preference": 300,
                                "relationship": 300, "taboo": 200}.get(_c, 200)
                        if len(_v) > _lim or _v.count("\n") >= 2:
                            _rid = self.storage.upsert_l1_working(user_id, _k, _v)
                            self._spawn_l1_embed(_rid, _k, _v)
                            logger.info(f"[反思] 超 L0 上限（{_c} 限 {_lim} 字，实际 {len(_v)} 字），已降级至 L1: {_k}")
                        else:
                            self.storage.upsert_l0(user_id, _c, _k, _v)
                if "l2" in data:
                    _pending_l2 = []   # 本批已写入条目，用于批内自去重（它们尚未入库，查不到）
                    for item in data["l2"][:5]:
                        _c2 = (item.get("content") or "").strip()
                        if not _c2:
                            continue
                        try:
                            _imp2 = max(0.0, min(1.0, float(item.get("importance", 0.5))))
                        except Exception:
                            _imp2 = 0.5
                        # 向量只算一次：查重、入库、批内比对都用它
                        _vec2 = None
                        if getattr(self, 'embedder', None) and getattr(self.embedder, 'enabled', False):
                            try:
                                _vec2 = await self.embedder.get_embedding(_c2)
                            except Exception as e:
                                logger.warning(f"[Cyrene Memory] 反思 L2 向量化失败: {e}")
                        _dup2 = None
                        if _vec2:
                            # ① 与库中既有 L2 比对
                            try:
                                _dup2 = await self._find_duplicate_l2(user_id, _c2, precomputed_vec=_vec2)
                            except Exception as e:
                                logger.warning(f"[Cyrene Memory] 反思 L2 查重异常，按新增处理: {e}")
                            # ② 与本批已接受的条目比对
                            if not _dup2 and _pending_l2:
                                for _p in _pending_l2:
                                    _s = cosine_similarity(_p["vec"], _vec2)
                                    if _s >= 0.80:
                                        _dup2 = {"id": _p["id"], "content": _p["content"], "score": _s}
                                        break
                        if _dup2:
                            self.storage.merge_l2_duplicate(_dup2["id"], _imp2)
                            logger.info(
                                f"[Cyrene Memory] L2 去重合并 score={_dup2['score']:.3f} 并入#{_dup2['id']} "
                                f"| 来源=反思 | 新: {_c2[:36]} | 原: {_dup2['content'][:36]}"
                            )
                            continue
                        _rid2 = self.storage.append_l2(
                            user_id, _c2,
                            importance=_imp2,
                            sentiment=item.get("sentiment", "neutral")
                        )
                        if _rid2:
                            if _vec2:
                                self.storage.save_embedding(_rid2, 'l2', vector_to_blob(_vec2))
                                _pending_l2.append({"id": _rid2, "content": _c2, "vec": _vec2})
                            else:
                                self._spawn_l2_embed(_rid2, _c2)
                logger.info(f"[Cyrene Memory] 反思完成: L0 写入 {len(data.get('l0', []))} 条, L2 写入 {len(data.get('l2', []))} 条")
                
            # 标记已反思
            _ids = [m['id'] for m in messages]
            if batch_id:
                try:
                    self.storage.commit_reflection(batch_id, _ids, user_id)
                except Exception as e:
                    logger.warning(f"[Cyrene Memory] 反思批次提交失败，原料保持未标记: {e}")
                    self.storage.set_reflection_state(batch_id, "failed", str(e))
            else:
                self.storage.mark_l1_reflected(_ids)
            
            # 归档清理逻辑
            import sqlite3, json, os, zipfile, time
            conn = self.storage._conn()
            conn.row_factory = sqlite3.Row
            try:
                # l1_working 表没有 is_reflected 列（只有 id/user_id/key/value/updated_at），
                # 原 SQL 必然抛 no such column 并被外层吞掉。改为按活跃度归档：
                # 超过 7 天未更新、且已跌出最近 50 条的条目才切片打包。
                cutoff = time.time() - 7 * 86400
                rows = conn.execute("""
                    SELECT * FROM l1_working AS t
                    WHERE t.updated_at < ?
                    AND t.id NOT IN (
                        SELECT x.id FROM l1_working AS x
                        WHERE x.user_id = t.user_id
                        ORDER BY x.updated_at DESC LIMIT 50
                    )
                """, (cutoff,)).fetchall()
                
                if rows:
                    archive_dir = os.path.join(os.path.dirname(self.storage.db_path), "archives")
                    os.makedirs(archive_dir, exist_ok=True)
                    date_str = time.strftime("%Y%m%d_%H%M%S")
                    jsonl_path = os.path.join(archive_dir, f"l1_archive_{date_str}.jsonl")
                    zip_path = os.path.join(archive_dir, f"l1_archive_{date_str}.zip")
                    
                    with open(jsonl_path, "w", encoding="utf-8") as f_json:
                        for r in rows:
                            f_json.write(json.dumps(dict(r), ensure_ascii=False) + "\n")
                    
                    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
                        zipf.write(jsonl_path, os.path.basename(jsonl_path))
                    
                    os.remove(jsonl_path)
                    
                    ids_to_delete = [str(r["id"]) for r in rows]
                    conn.execute(f"DELETE FROM l1_working WHERE id IN ({','.join(ids_to_delete)})")
                    conn.execute(f"DELETE FROM embeddings WHERE record_type='l1' AND record_id IN ({','.join(ids_to_delete)})")
                    conn.commit()
                    logger.info(f"[Cyrene Memory] 已归档并清理 {len(rows)} 条 L1 数据至 {zip_path}")
            except Exception as e:
                logger.warning(f"[Cyrene Memory] L1 归档失败: {e}")
            finally:
                conn.close()
        except Exception as e:
            logger.error(f"[Cyrene Memory] 解析反思结果失败: {e}, 原始输出: {result_text}")

    async def _call_llm_with_retry(self, prompt: str, primary: str, fallback: str, max_retries: int):
        """带重试和回退的模型调用。
        限流 / 超时 / 服务端不可用属于不可恢复错误，立即切下一个 provider，不做无谓等待。
        """
        import asyncio
        providers = []
        if primary:
            p = self.context.get_provider_by_id(primary)
            if p: providers.append(p)
        if fallback:
            p = self.context.get_provider_by_id(fallback)
            if p: providers.append(p)

        # 如果都没配，用默认
        if not providers:
            p = self.context.get_using_provider()
            if p: providers.append(p)

        CALL_TIMEOUT = 90  # 单次调用硬超时（秒）

        def _hopeless(msg: str) -> bool:
            """这些错误重试无意义，直接换 provider"""
            m = msg.lower()
            keys = ('429', 'rate limit', 'ratelimit', 'too many requests', 'quota',
                    'timeout', 'timed out', 'overloaded', '502', '503', '504',
                    '401', '403', 'insufficient')
            return any(k in m for k in keys)

        for provider in providers:
            try:
                pid = provider.meta().id
            except Exception:
                pid = "unknown"
            for attempt in range(max_retries):
                try:
                    resp = await asyncio.wait_for(provider.text_chat(prompt=prompt), timeout=CALL_TIMEOUT)
                    if resp and resp.completion_text:
                        return resp.completion_text
                    logger.warning(f"[Cyrene Memory] {pid} 返回空内容，切换下一个候选")
                    break
                except asyncio.TimeoutError:
                    logger.warning(f"[Cyrene Memory] {pid} 调用超时 {CALL_TIMEOUT}s，立即切换候选")
                    break
                except Exception as e:
                    msg = str(e)
                    if _hopeless(msg):
                        logger.warning(f"[Cyrene Memory] {pid} 限流/不可用，立即切换候选: {msg[:100]}")
                        break
                    logger.warning(f"[Cyrene Memory] {pid} 调用失败 (第 {attempt+1}/{max_retries} 次): {msg[:100]}")
                    if attempt < max_retries - 1:
                        await asyncio.sleep(1)
        logger.error("[Cyrene Memory] 所有候选模型均失败，本次反思跳过")
        return ""


    # ---------- 按需检索：执行过程中主动回查 ----------
    @filter.llm_tool(name="cyrene_search")
    @via_memory_service(tool=True)
    async def cyrene_search(self, event: AstrMessageEvent, query: str,
                            scope: str = "all", top: int = 5):
        '''在执行过程中主动检索记忆（项目交接、工作记忆和长期事件）。

        记忆块只在本轮开场注入一次，长任务跑到中途、需要回忆之前定过的路径/结论/待办时，用本工具回查。

        Args:
            query (string): 检索关键词，如 "openlist 挂载"、"压缩参数"
            scope (string): all / tasks（项目交接）/ l1（工作记忆）/ l2（长期事件），默认 all
            top (int): 返回条数，1-8，默认 5
        '''
        user_id = event.get_sender_id()
        q = (query or "").strip()
        if not user_id or not q:
            yield "检索词为空，未查询。"
            return
        try:
            top = max(1, min(int(top or 5), 8))
        except Exception:
            top = 5
        scope = (scope or "all").lower()
        parts = []
        try:
            if scope in ("all", "tasks"):
                tasks = recall_tasks(self.storage, user_id, q, limit=min(top, 3))
                if tasks:
                    parts.append("【项目交接 · 当前记录】\n" + "\n".join(
                        f"· [{t['status']}] {t['title']} → {t['summary'][:360]}" for t in tasks))
                    if scope == "all" and is_current_progress_query(q):
                        yield "\n\n".join(parts)[:1600]
                        return
            if scope in ("all", "l1", "working"):
                l1 = await self._recall_l1(user_id, q, top=top)
                if l1:
                    parts.append("【工作记忆】\n" + "\n".join(
                        f"· {d.get('key')} → {str(d.get('value'))[:200]}" for d in l1))
            if scope in ("all", "l2", "event"):
                l2 = await self._recall_l2(user_id, q, event=event)
                if l2:
                    parts.append("【长期事件】\n" + "\n".join(
                        f"· {str(d.get('content'))[:180]}" for d in l2[:top]))
        except Exception as e:
            logger.warning(f"[Cyrene Memory] 检索工具失败: {e}")
            yield f"检索出错：{e}"
            return
        if not parts:
            yield f"没有找到与「{q}」相关的记忆。"
            return
        yield (f"【记忆检索 · {q}】\n" + "\n\n".join(parts))[:1600]

    @filter.llm_tool(name="cyrene_get")
    @via_memory_service(tool=True)
    async def cyrene_get(self, event: AstrMessageEvent, key: str):
        '''按名称读取一条记忆的完整内容（先常驻画像，再工作记忆，最后长期事件）。

        取路径、端口、接口、配置项这类常量时用它，比 cyrene_search 更省。支持模糊匹配。

        Args:
            key (string): 键名或其中一段，如 "端口"、"Cyrene Web 访问地址"
        '''
        user_id = event.get_sender_id()
        k = (key or "").strip()
        if not user_id or not k:
            yield "键名为空，未查询。"
            return
        like = f"%{k}%"
        conn = self.storage._conn()
        conn.row_factory = sqlite3.Row
        try:
            rows0 = conn.execute(
                "SELECT category, key, value FROM l0_profile WHERE user_id=? AND key LIKE ? LIMIT 3",
                (user_id, like)).fetchall()
            rows1 = conn.execute(
                "SELECT key, value FROM l1_working WHERE user_id=? AND key LIKE ? "
                "ORDER BY (key = ?) DESC, last_used_at DESC LIMIT 5",
                (user_id, like, k)).fetchall()
            rows2 = conn.execute(
                "SELECT content FROM l2_events WHERE user_id=? AND content LIKE ? "
                "ORDER BY importance DESC LIMIT 2",
                (user_id, like)).fetchall()
        except Exception as e:
            logger.warning(f"[Cyrene Memory] 精确读取失败: {e}")
            yield f"读取出错：{e}"
            return
        finally:
            conn.close()

        parts = []
        for r in rows0:
            parts.append(f"[常驻/{r['category']}] {r['key']}：{str(r['value'])[:400]}")
        for r in rows1:
            parts.append(f"[工作] {r['key']}：{str(r['value'])[:400]}")
        for r in rows2:
            parts.append(f"[事件] {str(r['content'])[:150]}")
        if not parts:
            yield f"没找到键名含「{k}」的记忆。可以换用 cyrene_search 做语义检索。"
            return
        logger.info(f"[Cyrene Memory] cyrene_get 命中 {len(parts)} 条: {k}")
        yield (f"【{k}】\n" + "\n".join(parts))[:1500]

    @filter.llm_tool(name="cyrene_create_project")
    @via_memory_service(tool=True)
    async def cyrene_create_project(self, event: AstrMessageEvent, label: str):
        """创建一个项目（试点隔离）。"""
        sid = event.get_session_id()
        if not getattr(self, "pilot", None):
            yield "试点未启用。"; return
        yield str(self.pilot.create(sid, label))

    @filter.llm_tool(name="cyrene_bind_project")
    @via_memory_service(tool=True)
    async def cyrene_bind_project(self, event: AstrMessageEvent, project_id: str):
        """显式绑定当前会话到一个项目。"""
        if not getattr(self, "pilot", None):
            yield "试点未启用。"; return
        yield str(self.pilot.bind(event.get_session_id(), project_id))

    @filter.llm_tool(name="cyrene_read_project")
    @via_memory_service(tool=True)
    async def cyrene_read_project(self, event: AstrMessageEvent):
        """读取当前会话绑定项目的快照与修订号。"""
        if not getattr(self, "pilot", None):
            yield "试点未启用。"; return
        yield str(self.pilot.read(event.get_session_id()))

    @filter.llm_tool(name="cyrene_rename_project")
    @via_memory_service(tool=True)
    async def cyrene_rename_project(self, event: AstrMessageEvent, project_id: str, label: str):
        """重命名项目显示名（不改项目 ID）。"""
        if not getattr(self, "pilot", None):
            yield "试点未启用。"; return
        yield str(self.pilot.rename(event.get_session_id(), project_id, label))

    @filter.llm_tool(name="cyrene_patch_project")
    @via_memory_service(tool=True)
    async def cyrene_patch_project(self, event: AstrMessageEvent, project_id: str, revision: int, progress: str = "", blocker: str = "", next_step: str = "", deadline: str = ""):
        """带修订号写回项目进度；旧修订返回冲突。"""
        if not getattr(self, "pilot", None):
            yield "试点未启用。"; return
        changes = {k: v for k, v in {"progress": progress, "blocker": blocker, "next_step": next_step, "deadline": deadline}.items() if v != ""}
        yield str(self.pilot.patch(event.get_session_id(), project_id, revision, changes))

    @filter.llm_tool(name="cyrene_read_progress")
    @via_memory_service(tool=True)
    async def cyrene_read_progress(self, event: AstrMessageEvent):
        """QQ 指定私聊只读已由项目主人明确发布的共享进度。"""
        if not getattr(self, "pilot", None):
            yield "试点未启用。"; return
        res = self.pilot.read_progress(event.get_platform_id(), event.get_session_id())
        if isinstance(res, dict):
            status = res.get("status")
            ticket = res.get("share_ticket")
            state = {"shared": status == "ok" or bool(ticket),
                     "status": status, "ticket": ticket}
            # Request-local carrier: the standalone bridge reads this exact
            # event after the tool call, never a per-session side slot.
            try:
                event._pilot_bridge_share = state
            except Exception:
                pass
            try:
                event.set_extra("_pilot_bridge_share", state)
            except Exception:
                pass
            public = {"status": status}
            if res.get("progress") is not None:
                public["progress"] = res["progress"]
            yield str(public)
        else:
            yield str(res)

    @filter.on_decorating_result()
    async def pilot_qq_final_gate(self, event: AstrMessageEvent):
        """最终发送前复核：可暂停等待测试指令，超时取消；撤销后剥离并清空。"""
        if os.environ.get("PILOT_QQ_GATE") != "1":
            return
        target = os.environ.get("PILOT_QQ_PLATFORM", "pilot-qq")
        account = os.environ.get("PILOT_QQ_ACCOUNT", "pilot-user")
        umo = getattr(event, "unified_msg_origin", "")
        if umo != f"{target}:FriendMessage:{account}":
            return
        result = event.get_result()
        if result is None or not getattr(result, "chain", None):
            return
        import uuid as _uuid, asyncio as _asyncio, json as _json, time as _time
        reqid = _uuid.uuid4().hex[:10]
        try:
            event.set_extra("_pilot_req_id", reqid)
        except Exception:
            pass
        text = " ".join(str(getattr(c, "text", "")) for c in result.chain)
        marker = os.environ.get("PILOT_QQ_PAUSE_MARKER", "示例分享")
        hold_marker = os.environ.get("PILOT_QQ_HOLD_MARKER", "示例分享暂停")
        hold_timeout = float(os.environ.get("PILOT_QQ_HOLD_TIMEOUT", "25") or 25)
        ctl_path = os.environ.get("PILOT_QQ_HOLD_CTL", "/tmp/pilot_qq_hold.json")
        canceled = False
        if hold_marker and hold_marker in text:
            logger.info(f"[pilot_gate] HOLD_START req={reqid} chars={len(text)} timeout={hold_timeout}")
            deadline = _time.time() + hold_timeout
            action = None
            while _time.time() < deadline:
                try:
                    with open(ctl_path, "r", encoding="utf-8") as fh:
                        cmd = _json.load(fh)
                    if isinstance(cmd, dict) and str(cmd.get("req", "")) == reqid:
                        action = str(cmd.get("action", ""))
                        try:
                            os.remove(ctl_path)
                        except OSError:
                            pass
                        break
                except Exception:
                    pass
                await _asyncio.sleep(0.2)
            if action == "release":
                logger.info(f"[pilot_gate] HOLD_RELEASE req={reqid} action=release")
            else:
                canceled = True
                logger.info(f"[pilot_gate] HOLD_RELEASE req={reqid} action={action or 'timeout'} canceled=1")
        if canceled:
            result.chain = []
            try:
                event.set_result(None)
            except Exception:
                pass
            logger.info(f"[pilot_gate] FINAL req={reqid} allow=False live=N stripped=0 kept=0 chars=0 blocked=0 canceled=1")
            return
        remote = getattr(self, "remote_memory", None)
        share_marked = False
        share_ticket, share_status = None, ""
        if remote is not None and hasattr(remote, "share_state"):
            try:
                state = remote.share_state(event)
                share_marked = bool(state.get("shared"))
                share_ticket = state.get("ticket")
                share_status = state.get("status") or ""
            except Exception:
                share_marked, share_status = True, "unavailable"
        else:
            try:
                state = getattr(event, "_pilot_share_state", None)
            except Exception:
                state = None
            if isinstance(state, dict):
                share_marked = bool(state.get("shared"))
                share_ticket = state.get("ticket")
                share_status = state.get("status") or ""
            try:
                ticket = event.get_extra("_pilot_share_ticket", None)
                status = event.get_extra("_pilot_share_status", None)
                if isinstance(ticket, str) and ticket:
                    share_ticket, share_marked = ticket, True
                if isinstance(status, str) and status:
                    share_status = status
                    if status == "ok":
                        share_marked = True
            except Exception:
                pass
        # Keep a whole-turn shared mark once any shared body was handed out.
        # A missing/lost ticket must still cancel the entire reply.
        if share_marked or share_ticket or share_status == "ok":
            # A turn that consumed published progress is a shared reply. It
            # must be re-authorized as a whole; never let rewritten text pass
            # because an old-vs-live string comparison missed it.
            allow, status = False, "unavailable"
            if not share_ticket:
                status = "missing_ticket"
            elif getattr(self, "remote_memory", None) is not None:
                try:
                    identity = self.remote_memory.identity(event)
                    if identity is None:
                        status = "denied"
                    else:
                        g = await self.remote_memory.call(
                            identity, "gate_finish", ticket=str(share_ticket)
                        )
                        allow = bool(g.get("allow"))
                        status = str(g.get("status") or ("ok" if allow else "denied"))
                except Exception:
                    allow, status = False, "unavailable"
            elif getattr(self, "pilot", None) is not None:
                try:
                    g = self.pilot.finish_gate(
                        event.get_platform_id(),
                        event.get_session_id(),
                        str(share_ticket),
                    )
                    allow = bool(g.get("allow"))
                    status = str(g.get("status") or ("ok" if allow else "denied"))
                except Exception:
                    allow, status = False, "unavailable"
            if not allow:
                stripped = len(result.chain or [])
                result.chain = []
                try:
                    event.set_result(None)
                except Exception:
                    pass
                logger.info(f"[pilot_gate] FINAL req={reqid} allow=False mode=shared status={status} stripped={stripped} kept=0 chars=0")
                return
            remaining = sum(len(str(getattr(c, "text", ""))) for c in (result.chain or []))
            logger.info(f"[pilot_gate] FINAL req={reqid} allow=True mode=shared status={status} stripped=0 kept={len(result.chain or [])} chars={remaining}")
            self._guard_pilot_send(event, reqid)
            return
        allow, live, blocked = False, "", []
        if getattr(self, "remote_memory", None) is not None:
            try:
                identity = self.remote_memory.identity(event)
                if identity is not None:
                    g = await self.remote_memory.call(identity, "gate")
                    allow = bool(g.get("allow"))
                    live = g.get("live") or ""
                    blocked = [str(b) for b in (g.get("blocked") or []) if b]
            except Exception:
                allow = False
        from .pilot_gate import filter_chain
        kept, stripped = filter_chain(result.chain or [], allow=allow, live=live,
                                      blocked=blocked, marker=marker)
        result.chain = kept
        remaining = sum(len(str(getattr(c, "text", ""))) for c in (result.chain or []))
        logger.info(f"[pilot_gate] FINAL req={reqid} allow={allow} mode=normal live={'Y' if allow else 'N'} stripped={stripped} kept={len(result.chain or [])} chars={remaining} blocked={len(blocked)}")
        if not result.chain:
            try:
                event.set_result(None)
            except Exception:
                pass
            return
        self._guard_pilot_send(event, reqid)

    def _guard_pilot_send(self, event, reqid):
        """Make RespondStage send failures log metadata, not message bodies."""
        original = getattr(event, "send", None)
        if not callable(original) or getattr(event, "_pilot_send_guard", False):
            return

        async def guarded_send(message):
            try:
                return await original(message)
            except Exception as exc:
                try:
                    chain = getattr(message, "chain", None)
                    if isinstance(chain, list):
                        chain.clear()
                except Exception:
                    pass
                logger.error(f"[pilot_send] SEND_FAIL req={reqid} error_type={type(exc).__name__}")
                raise RuntimeError("消息发送失败") from None

        try:
            event._pilot_send_guard = True
            event.send = guarded_send
        except Exception:
            pass

    @filter.after_message_sent()
    async def pilot_qq_after_sent(self, event: AstrMessageEvent):
        if os.environ.get("PILOT_QQ_GATE") != "1":
            return
        target = os.environ.get("PILOT_QQ_PLATFORM", "pilot-qq")
        account = os.environ.get("PILOT_QQ_ACCOUNT", "pilot-user")
        umo = getattr(event, "unified_msg_origin", "")
        if umo != f"{target}:FriendMessage:{account}":
            return
        reqid = "?"
        try:
            reqid = event.get_extra("_pilot_req_id", "?")
        except Exception:
            pass
        text = ""
        try:
            result = event.get_result()
            if result is not None and getattr(result, "chain", None):
                text = " ".join(str(getattr(c, "text", "")) for c in result.chain)
        except Exception:
            pass
        logger.info(f"[pilot_send] AFTER_SENT req={reqid} chars={len(text)}")

    @filter.llm_tool(name="cyrene_update_task")
    @via_memory_service(tool=True)
    async def cyrene_update_task(self, event: AstrMessageEvent,
                                 title: str, summary: str, status: str = "active",
                                 task_id: int = 0, create_new: bool = False):
        '''更新或创建一个长线任务（Task Board）。

        触发条件：当用户要求进行复杂的、多步骤的排查、写代码、配置环境时，【必须立即调用本工具创建任务】。
        当任务有新的进展、或者遇到阻碍时，更新 summary 并保持 active/paused。
        当任务彻底完成时，将 status 设为 "done"。
        跨会话交接时，从 tasks 检索结果沿用该项目的原有标题。按「下一步、当前进度、卡点、
        目标、已核实的资料绝对路径」填写简短交接；需保留上一条仍有效的资料路径和决定。

        写前对象确认（R1 / Issue #16）：
        - 更新已有任务时优先传 task_id（从 cyrene_search 任务结果或澄清提示里获得），
          按 ID 精确更新，不受同名/相近标题干扰；
        - 用户确认后要「明确新建」一个与已有任务标题相似（甚至相同）的新任务时，
          传 create_new=true；不带该参数时，同名多项或近似歧义会先澄清、零写入；
        - 标题会自动做空格规范化（折叠连续空白），匹配、落库与提示使用同一结果。

        Args:
            title (string): 任务核心标题，如 "配置 MCP 通信"、"排查安卓构建"
            summary (string): 当前最新的进度摘要，包含卡点或关键结论
            status (string): 状态，从 active/paused/done 中选一个
            task_id (integer): 可选；要更新的既有任务 ID。给了就按 ID 精确更新并校验归属，
                不再做同名/近似歧义拦截；未给且目标不唯一时会澄清并列出候选 ID。
            create_new (boolean): 可选；true 表示用户已确认「明确新建」，总是插入新任务，
                即使存在同名或相近标题；默认 false 时近似歧义会先澄清、零写入。
        '''
        user_id = event.get_sender_id()
        if not user_id:
            yield "无法识别用户，未记录。"
            return
        # R1 返工：标题规范化贯穿匹配、写入与提示（折叠连续空白、去首尾空格）。
        title = self.storage.normalize_title(title)
        if not title:
            yield "未写入：任务标题为空，无法定位写入对象。"
            return
        if getattr(self, "pilot", None) and self.pilot.legacy_denied(event.get_session_id(), title):
            logger.info(f"[Cyrene Memory] 旧入口被服务端拒绝（受管项目）: {title}")
            yield "已拒绝：该任务受管于项目试点，旧入口不能写入。"
            return

        # 按 ID 精确更新（R1 返工 / Issue #16）：校验任务属于当前用户，
        # 不再经过同名/近似歧义逻辑。
        if task_id:
            target = self.storage.get_task_by_id(user_id, int(task_id))
            if target is None:
                yield f"未写入：任务 ID {task_id} 不存在或不属于当前用户，请用 cyrene_search 核对后重试。"
                return
            # 按 ID 更新时以目标任务的规范化标题为准，避免提示与库里标题不一致。
            target_title = self.storage.normalize_title(target.get("title")) or title
            # 受管项目保护必须针对真实目标执行：调用方传入的标题可能与目标不同。
            if getattr(self, "pilot", None) and self.pilot.legacy_denied(
                event.get_session_id(), target_title
            ):
                logger.info(f"[Cyrene Memory] 旧入口被服务端拒绝（受管项目，按 ID）: {target_title}")
                yield "已拒绝：该任务受管于项目试点，旧入口不能写入。"
                return
            existing = target.get("summary")
            if has_sections(existing) and not has_sections(summary):
                logger.info(f"[Cyrene Memory] Task 写回被拒（无分段标签）: {target_title}")
                yield (
                    f"未写入：[{target.get('title')}] 已有分段记录，这条摘要没有分段标签，"
                    "整体覆盖会丢掉未提交的内容。请按「进度：…；下一步：…」分段重提，"
                    "其余段落会自动保留。"
                )
                return
            self.storage.upsert_task(user_id, target_title, status, summary, task_id=int(task_id))
            logger.info(f"[Cyrene Memory] Task 按 ID 更新: #{task_id} {target_title} [{status}]")
            yield f"已更新任务：[#{task_id}][{status}] {target_title}"
            return

        # 写前对象确认（R1 / Issue #16）：真实写入目标不唯一或有歧义时
        # 不写、也不顺手新建，先让模型/用户确认具体对象。
        # create_new=true（用户已确认明确新建）时跳过歧义拦截，总是插入新任务。
        if isinstance(create_new, str):
            create = create_new.strip().lower() in ("true", "1", "yes")
        else:
            create = bool(create_new)
        if not create:
            similar = self.storage.find_similar_open_tasks(user_id, title)
            exact = [row for row in similar
                     if self.storage.normalize_title(row.get("title")) == title]
            exact_ids = {row.get("id") for row in exact}
            others = [row for row in similar if row.get("id") not in exact_ids]
            if len(exact) > 1:
                logger.info(f"[Cyrene Memory] Task 写前确认拦截（同名多项）: {title}")
                titles = "、".join(f"[{row.get('title')}#ID {row.get('id')}]" for row in exact)
                yield (
                    f"未写入：找到 {len(exact)} 个同名未完成任务（{titles}），"
                    "目标不唯一。请确认要更新哪一项：带该任务的 task_id 重新调用本工具"
                    "（按 ID 精确更新）；用户已确认要新建同名任务时，带 create_new=true 重新调用。"
                )
                return
            if not exact and others:
                logger.info(f"[Cyrene Memory] Task 写前确认拦截（近似歧义）: {title}")
                titles = "、".join(f"[{row.get('title')}#ID {row.get('id')}]" for row in others[:5])
                yield (
                    f"未写入：没有与「{title}」完全同名的未完成任务，但存在相近任务（{titles}）。"
                    "如果是更新它们，请带对应 task_id 重新调用；"
                    "用户已确认确属新任务时，带 create_new=true 重新调用。本次不会自动新建。"
                )
                return

        # 明确新建（create_new=true）不读取既有同名任务的摘要，因此不会被
        # 既有任务的分段写回保护误拦；分段保护只约束更新既有任务。
        existing = None if create else self.storage.get_task_summary(user_id, title)
        if has_sections(existing) and not has_sections(summary):
            # 已有分段的交接记录，不接受无标签整段文本：整体覆盖会把
            # 要求、资料、下一步一起抹掉。不写库，要求按段重提。
            logger.info(f"[Cyrene Memory] Task 写回被拒（无分段标签）: {title}")
            yield (
                f"未写入：[{title}] 已有分段记录，这条摘要没有分段标签，"
                "整体覆盖会丢掉未提交的内容。请按「进度：…；下一步：…」分段重提，"
                "其余段落会自动保留。"
            )
            return

        self.storage.upsert_task(user_id, title, status, summary, create=create)
        logger.info(f"[Cyrene Memory] Task 更新: {title} [{status}]" + ("（明确新建）" if create else ""))
        yield f"已更新任务：[{status}] {title}"

    @filter.llm_tool(name="cyrene_update_working_memory")
    @via_memory_service(tool=True)
    async def cyrene_update_working_memory(self, event: AstrMessageEvent, key: str, value: str, old_key: str = "", force: str = ""):
        '''更新当前的工作记忆（L1）。
        
        当用户在讨论具体的技术排查、项目文件路径、正在修改的代码、临时配置时，【必须调用本工具记录工作状态】。

        **重要纠错功能**：
        如果你在对话中发现新事实与旧的记忆发生了冲突（比如路径变了、IP 换了），请使用融合逻辑：
        1. 提取旧记忆中有用的其他信息，与新信息合并。
        2. 将合并后的最新完整事实填入 `value`。
        3. 将过时的旧记忆的键名填入 `old_key`。系统会自动将旧条目删除，避免冲突。
        4. 如果没有冲突，或者只是新增，请将 `old_key` 留空。

        Args:
            key (string): 新记忆的键名，如 "C项目路径"、"当前报错"
            value (string): 融合了新旧信息后最准确的值
            old_key (string): 需要被覆盖/删除的旧冲突键名（如果没有冲突则不填）
            force (string): 填 "true" 表示确认与既有条目并存（仅当系统提示"已存在相似条目"、而你确认这是两件事时使用）
        '''
        user_id = event.get_sender_id()
        if not user_id:
            yield "无法识别用户。"
            return
            
        # 如果传了 old_key，且与 key 不同，执行融合纠错（删掉旧条目）
        _has_old = bool(old_key and old_key.strip() and old_key.strip() != key)
        if _has_old:
            self.storage.delete_l1_working_by_key(user_id, old_key.strip())
            logger.info(f"[Cyrene Memory] L1 融合纠错: 已删除过时记忆 {old_key}")
            
        # 写前撞库：模型没指定 old_key、也没声明 force 时，先看是否已有近似条目。
        # 命中只返回提示、不落库 —— 自动合并会误删，决定权留给模型。
        if not _has_old and str(force).strip().lower() not in ("true", "1", "yes"):
            _dup = await self._find_similar_l1(user_id, key, value)
            if _dup:
                logger.info(f"[Cyrene Memory] L1 撞库命中: {_dup['key']} (相似度 {_dup['score']:.2f})，已拦截待模型确认")
                yield (f"已存在相似条目「{_dup['key']}」：{_dup['value'][:50]}"
                       f"（相似度 {_dup['score']:.2f}），本次写入已拦截。\n"
                       f"· 要替换它 → old_key='{_dup['key']}' 重新调用\n"
                       f"· 确认是两件并存的事 → 带 force='true' 重新调用")
                return

        _rid = self.storage.upsert_l1_working(user_id, key, value)
        self._spawn_l1_embed(_rid, key, value)
        logger.info(f"[Cyrene Memory] L1 工作记忆写入: {key} = {value}")
        yield f"已更新工作记忆：{key}"
