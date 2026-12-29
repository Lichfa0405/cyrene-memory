"""Single-user local chat host for the existing memory plugin."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace

from cyrene_mind.runtime import build_runtime, legacy_pipeline

from . import private_recall
from .main import CyreneMemoryPlugin
from .page_api import PAGE_API_PREFIX
from .pilot_bridge import progress_bridge_response
from .remote_memory import bridge_token
from .reflection_config import configured_reflection_mode, old_thinker_reflection_enabled
from .standalone_host import (
    NAMESPACE,
    AstrMessageEvent,
    Context,
    LLMResponse,
    ProviderRequest,
)
from .standalone_model import ChatModel, ModelError
from .storage import CyreneStorage
from . import tool_receipts

_SESSION = re.compile(r"[a-f0-9]{32}")
_LOG = logging.getLogger(__name__)
_TOOL_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean"}


class LocalContext(Context):
    def __init__(self, models, default_model):
        self.models = models
        self.default_model = default_model
        self.routes = {}
        self.request = ContextVar("page_request")

    def register_web_api(self, path, handler, methods, _description):
        for method in methods:
            self.routes[method, path] = handler

    def page_request(self):
        return self.request.get()

    def get_provider_by_id(self, name):
        return self.models.get(name)

    def get_using_provider(self):
        return self.models.get(self.default_model)


class LocalMemory(CyreneMemoryPlugin):
    def __init__(self, context, config, db_path):
        self.db_path = db_path
        super().__init__(context, config)

    def _open_storage(self):
        return CyreneStorage(str(self.db_path))

    async def _stop_with_direct_reply(self, event, text):
        event.direct_reply = text
        return True

    async def _get_llm_response(self, prompt):
        provider = self.context.get_using_provider()
        if provider is None:
            raise ModelError("请先配置聊天模型。")
        response = await provider.text_chat(prompt=prompt)
        if not response.completion_text.strip():
            raise ModelError("模型未返回正文。")
        return response.completion_text

    async def cyrene_webui(self, event):
        yield event.plain_result("请点击聊天页顶部的「记忆管理」。")


def _local_file(directory: Path, name: str) -> Path:
    path = directory / name
    if path.is_symlink():
        raise ValueError(f"本地数据文件不能是符号链接：{name}")
    return path


def _tool_spec(name, handler):
    properties, required = {}, []
    for parameter in list(inspect.signature(handler).parameters.values())[1:]:
        properties[parameter.name] = {"type": _TOOL_TYPES[parameter.annotation]}
        if parameter.default is inspect.Parameter.empty:
            required.append(parameter.name)
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": inspect.getdoc(handler) or name,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


def _bridge_text(payload, key, limit, default=""):
    value = payload.get(key, default)
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"无效的记忆接口字段：{key}")
    return value


_COMMAND_RE = re.compile(
    r'@filter\.command\(\s*["\']([A-Za-z0-9_]+)["\']\s*\)'
    r'(?:\s*@[\w.]+\([^)]*\))*'
    r'\s*async def (\w+)',
)


_TOOL_RE = re.compile(
    r'@filter\.llm_tool\(\s*name=["\']([A-Za-z0-9_]+)["\']\s*\)'
    r'(?:\s*@[\w.]+\([^)]*\))*'
    r'\s*async def (\w+)',
)


class LocalChat:
    def __init__(self, data_dir: Path, settings: dict, *, r24_test_models=None):
        data_dir = data_dir.resolve()
        self.actor = settings.get("owner_user_id", "local")
        subject = settings.get("subject_id", "local")
        if not all(isinstance(x, str) and x.strip() for x in (self.actor, subject)):
            raise ValueError("owner_user_id 和 subject_id 必须是非空字符串。")

        config = dict(settings.get("memory", {}))
        config["page_api"] = {"owner_user_id": self.actor}
        config["core_shadow_subject_map"] = {NAMESPACE: {self.actor: subject}}
        self.bridge_token = None
        self.bridge_platform = None
        bridge = settings.get("astrbot_bridge", {})
        self.tool_receipts_enabled = bridge.get("tool_receipts_enabled") is True
        if bridge.get("enabled", False):
            self.bridge_platform = bridge["platform_id"]
            self.bridge_platforms = tuple(
                bridge.get("platform_ids") or (self.bridge_platform,)
            )
            for item in self.bridge_platforms:
                if (
                    not isinstance(item, str)
                    or not item.strip()
                    or item == NAMESPACE
                ):
                    raise ValueError(
                        "AstrBot 桥接需使用独立的平台 ID，授权账号须与旧库归属一致。"
                    )
            if bridge.get("sender_id") != self.actor:
                raise ValueError(
                    "AstrBot 桥接需使用独立的平台 ID，授权账号须与旧库归属一致。"
                )
            self.bridge_token = bridge_token()
            for item in self.bridge_platforms:
                config["core_shadow_subject_map"][item] = {self.actor: subject}
        core_db = _local_file(data_dir, "core.db")
        config["core_shadow_db"] = str(core_db)
        config["embedding"] = {"enabled": False, **config.get("embedding", {})}
        # Normalize old explicit flags without granting authority. A new DB
        # begins off; explicit persisted configuration is only an initial seed.
        opts = settings.get("thinker")
        reflection_settings = config.get("reflection", {})
        reflection_mode = configured_reflection_mode(
            reflection_settings, thinker_enabled=old_thinker_reflection_enabled(opts)
        )
        r24 = None
        if "demiurge_r24" in settings:
            from .r24_host import prepare as prepare_r24
            r24 = prepare_r24(data_dir, settings, self.actor, reflection_mode,
                              test_models=r24_test_models)
        config["reflection"] = {
            **(reflection_settings if isinstance(reflection_settings, dict) else {}),
            "mode": reflection_mode,
            "enabled": reflection_mode == "legacy",
        }
        living_db = _local_file(data_dir, "livingmemory.db")
        config["livingmemory_compat"] = {
            **config.get("livingmemory_compat", {}),
            "db_path": str(living_db) if living_db.is_file() else "",
        }
        models = {
            name: ChatModel(name, entry)
            for name, entry in settings.get("models", {}).items()
        }
        default_model = settings.get("chat_model", "default")
        if models and default_model not in models:
            raise ValueError("chat_model 必须对应 models 中的一个配置。")
        data_dir.mkdir(parents=True, exist_ok=True)
        if not core_db.exists():
            # The production entry requires an existing Core database.
            build_runtime(str(core_db), legacy_pipeline()).close()
        self.context = LocalContext(models, default_model)
        self.plugin = LocalMemory(
            self.context, config, _local_file(data_dir, "cyrene_memory.db")
        )
        if self.plugin.commitments is None:
            raise RuntimeError("承诺模块启动失败，请检查 Core 安装和本地数据目录。")
        # Memory is the single owner of mode and source reservations. Startup
        # may create a missing owner row, never overwrite another host's mode.
        # A mismatch or unavailable ledger disables reflection, not normal chat.
        authority = getattr(self.plugin, "reflection_authority", None)
        self.reflection_mode = "off"
        if r24 is not None and authority is None:
            raise ValueError("R2.4 无法确认宿主反思授权")
        if authority is not None:
            try:
                stored_mode, _epoch = authority.initialize_mode(self.actor, reflection_mode)
                if r24 is not None and stored_mode != "off":
                    raise ValueError("R2.4 试点不修改已启用的反思模式")
                if stored_mode == reflection_mode:
                    self.reflection_mode = reflection_mode
                else:
                    _LOG.warning("反思配置与持久模式不一致，本进程保持反思关闭")
            except Exception:
                if r24 is not None:
                    raise ValueError("R2.4 无法确认宿主反思关闭") from None
                # Avoid exposing paths / raw database errors in host logs.
                _LOG.warning("反思原料账本不可用，本进程保持反思关闭")
        config["reflection"]["enabled"] = self.reflection_mode == "legacy"
        config["reflection"]["mode"] = self.reflection_mode
        self.everos_adapter = None
        adapter_settings = settings.get("everos_adapter") or {}
        if adapter_settings.get("enabled", False):
            import sys as _sys
            from pathlib import Path as _Path
            _exp = _Path(__file__).resolve().parent / "experiments" / "everos_adapter"
            if str(_exp) not in _sys.path:
                _sys.path.insert(0, str(_exp))
            from adapter import EverOSAdapter, build_config_from_settings
            cfg = build_config_from_settings(
                adapter_settings,
                actor=self.actor,
                data_dir=data_dir,
                cyrene_db=str(_local_file(data_dir, "cyrene_memory.db")),
                source_map_path=str(data_dir / "everos_source_map.json"),
            )
            self.everos_adapter = EverOSAdapter(cfg)
            self.plugin.everos_adapter = self.everos_adapter
        if self.bridge_platform and config.get("core_recall_pilot_enable", False):
            # The existing direct-reply pilot is intentionally limited to one entry.
            if self.plugin.private_pilot is not None:
                self.plugin.private_pilot.close()
            self.plugin.private_pilot = private_recall.build_from_config(
                {
                    **config,
                    "core_shadow_subject_map": {
                        self.bridge_platform: {self.actor: subject}
                    },
                }
            )
        self.commands = {}
        self.tools = {}
        # 真实 AstrBot 的 @filter.command 不把命令名留在函数属性上，
        # 只能从类源码里把「装饰器 → 函数名」的对应关系抓出来。
        source = inspect.getsource(CyreneMemoryPlugin)
        for match in _COMMAND_RE.finditer(source):
            name, method_name = match.group(1), match.group(2)
            handler = getattr(self.plugin, method_name, None)
            if handler is not None:
                self.commands[name] = handler
        for match in _TOOL_RE.finditer(source):
            name, method_name = match.group(1), match.group(2)
            handler = getattr(self.plugin, method_name, None)
            if handler is not None:
                self.tools[name] = handler
        for method in vars(CyreneMemoryPlugin).values():
            command = getattr(method, "local_command", None)
            if command and command not in self.commands:
                self.commands[command] = getattr(self.plugin, method.__name__)
            tool = getattr(method, "local_tool", None)
            if tool:
                self.tools[tool] = getattr(self.plugin, method.__name__)
        self.tool_specs = [
            _tool_spec(name, method) for name, method in self.tools.items()
        ]
        self.lock = asyncio.Lock()
        self.chat_lock = asyncio.Lock()
        self.thinker = None
        if r24 is not None:
            self.thinker = r24.build(data_dir, self.actor)
        elif isinstance(opts, dict) and opts.get("enabled") is True:
            from .thinker import build
            review_authority = authority if self.reflection_mode == "thinker_review" else None
            if review_authority is None:
                opts = {**opts, "reflection": {}}
            self.thinker = build(
                data_dir, self.actor, opts, models, factory=ChatModel,
                reflection_authority=review_authority,
            )
        # Continuous reflection maintenance is an independent, default-off
        # opt-in. It never falls back to ordinary chat models, never runs
        # beside the incompatible R2.4 pilot, and configuration alone never
        # starts it: persisted control state plus start() are required.
        self.reflection_auto = None
        self._reflection_auto_raw = settings.get("reflection_auto")
        self._reflection_auto_model_ready = False
        auto_opts = self._reflection_auto_raw
        if (r24 is None and isinstance(auto_opts, dict)
                and auto_opts.get("enabled") is True):
            try:
                from .reflection_auto import ReflectionAuto, build_auto_model, normalize_settings
                normalized = normalize_settings(auto_opts)
                auto_model = (build_auto_model(normalized)
                              if normalized["model"] is not None else None)
                self._reflection_auto_model_ready = auto_model is not None
                if self.reflection_mode == "thinker_review" and authority is not None:
                    self.reflection_auto = ReflectionAuto.from_settings(
                        _local_file(data_dir, "cyrene_memory.db"), self.actor, auto_opts,
                        authority=authority, model=auto_model,
                    )
            except Exception:
                _LOG.warning("自动反思配置不可用，本进程保持自动反思关闭")
                self.reflection_auto = None

    def start(self):
        """Start optional service-owned background workers."""
        if self.thinker is not None:
            self.thinker.start()
        if self.reflection_auto is not None:
            try:
                self.reflection_auto.start(initial_only=True)
                self.reflection_auto.start_background()
            except (RuntimeError, ValueError):
                _LOG.warning("自动反思后台轮询未启动")

    def reflection_auto_status(self):
        """Sanitized status contract for the local dashboard / Matrix bridge."""
        if self.reflection_auto is not None:
            return self.reflection_auto.matrix_status()
        from .reflection_auto import status_for
        raw = self._reflection_auto_raw if isinstance(self._reflection_auto_raw, dict) else {}
        return status_for(
            self.plugin.storage.db_path, self.actor, raw,
            model_configured=self._reflection_auto_model_ready,
        )

    def _event(self, session, text=""):
        if not isinstance(session, str) or not _SESSION.fullmatch(session):
            raise ValueError("会话编号无效，请尝试开启新会话。")
        return AstrMessageEvent(text, self.actor, session)

    def history(self, session):
        event = self._event(session)
        connection = self.plugin.storage._conn()
        try:
            rows = connection.execute(
                "SELECT role, content FROM event_stream "
                "WHERE user_id=? AND session=? AND kind='chat' AND role IN ('user','assistant') "
                "ORDER BY id DESC LIMIT 32",
                (self.actor, event.unified_msg_origin),
            ).fetchall()
        finally:
            connection.close()
        return [dict(row) for row in reversed(rows)]

    async def chat(self, session, text):
        if not isinstance(text, str) or not (0 < len(text.strip()) <= 8192):
            raise ValueError("消息长度须为 1 至 8192 字符。")
        event = self._event(session, text.strip())
        async with self.chat_lock:
            async with self.lock:
                if self._is_command(event.message_str):
                    return await self._command(event)
                request = ProviderRequest(event.message_str)
                await self.plugin.on_llm_request(event, request)
            if event.direct_reply is not None:
                response = LLMResponse(event.direct_reply)
            elif event in self.plugin._pilot_direct:
                response = LLMResponse("")
            else:
                model = self.context.get_using_provider()
                if model is None:
                    raise ModelError("请先配置聊天模型。记忆和承诺命令仍可直接使用。")
                history = self.history(session)
                messages = list(history)
                messages.append({"role": "user", "content": request.prompt})
                response = LLMResponse(await self._model_reply(model, event, messages))
            async with self.lock:
                await self.plugin.on_llm_response(event, response)
            return response.completion_text

    def _is_command(self, text):
        """只有斜杠后紧接已注册命令名才算命令。

        以绝对路径开头的问句（如「/workspace/docs/要求.md 在哪」）在真机复验里
        被误判成命令，直接回「命令不存在」。这里要求首段与命令表精确匹配，
        路径里的斜杠自然排除在外。
        """
        parts = text[1:].split(maxsplit=1)
        if not text.startswith("/") or not parts:
            return False
        name = parts[0]
        return name == "help" or name in self.commands

    async def _command(self, event):
        parts = event.message_str[1:].split(maxsplit=1)
        if not parts:
            return "用 /help 查看可用命令。"
        command = parts[0]
        args = parts[1] if len(parts) == 2 else ""
        if command == "help":
            return "可用命令\n" + "\n".join(
                f"/{name}" for name in sorted(self.commands)
            )
        handler = self.commands.get(command)
        if handler is None:
            return "命令不存在。用 /help 查看可用命令。"
        if command.endswith("_clear") and args.strip() != "确认":
            return f"此命令会永久清除当前账号该层记忆。请用 /{command} 确认。"
        extra = {"kind": args.strip()} if command == "cyrene_facts" else {}
        return "\n".join([part async for part in handler(event, **extra)])

    async def astrbot_memory(self, payload):
        if (
            self.bridge_token is None
            or payload.get("platform_id") not in self.bridge_platforms
            or payload.get("sender_id") != self.actor
        ):
            raise PermissionError("这个 QQ 私聊入口未获授权。")
        session = _bridge_text(payload, "session_id", 256)
        if not session:
            raise ValueError("会话编号为空。")
        event = AstrMessageEvent(
            _bridge_text(payload, "text", 16000),
            self.actor,
            session,
            namespace=payload.get("platform_id"),
        )
        if payload.get("action") == "tool_receipt":
            if not self.tool_receipts_enabled:
                raise PermissionError("tool receipts disabled")
            # Never acquire the ordinary chat lock for receipt I/O.
            result = await asyncio.to_thread(
                tool_receipts.record, self.plugin, event,
                _bridge_text(payload, "receipt_id", 32),
                _bridge_text(payload, "name", 128),
                _bridge_text(payload, "arguments", 300),
                _bridge_text(payload, "output", 200000),
            )
            if not result["duplicate"]:
                try:
                    await asyncio.to_thread(self.plugin._cleanup_tool_evidence)
                except OSError:
                    _LOG.warning("工具原文清理失败，事件已提交")
            return result
        async with self.lock:
            action = payload.get("action")
            if action == "prepare":
                if not event.message_str.strip():
                    return {}
                request = ProviderRequest("")
                await self.plugin.on_llm_request(event, request)
                direct = event.direct_reply or self.plugin._pilot_direct.pop(
                    event, None
                )
                return {"prefix": request.prompt, "direct": direct}
            if action == "record":
                response = LLMResponse(_bridge_text(payload, "reply", 100000))
                await self.plugin.on_llm_response(event, response)
                return {"ok": True}
            name = _bridge_text(payload, "name", 128)
            if action == "gate":
                pilot = getattr(self.plugin, "pilot", None)
                if pilot is None:
                    return {"allow": False, "live": "", "blocked": []}
                return pilot.gate(payload.get("platform_id"), session)
            if action == "gate_finish":
                pilot = getattr(self.plugin, "pilot", None)
                if pilot is None:
                    return {"allow": False, "status": "unavailable"}
                return pilot.finish_gate(
                    payload.get("platform_id"),
                    session,
                    _bridge_text(payload, "ticket", 512),
                )
            if action == "command" and name in self.commands:
                args = _bridge_text(payload, "arguments", 8192)
                event.message_str = f"/{name} {args}".strip()
                return {"reply": await self._command(event)}
            if action == "tool" and name in self.tools:
                raw_arguments = payload.get("arguments")
                result = await self._call_tool(
                    event,
                    name,
                    raw_arguments
                    if isinstance(raw_arguments, str)
                    else json.dumps(raw_arguments),
                    record_evidence=False,
                )
                if name == "cyrene_read_progress":
                    return progress_bridge_response(event, result)
                return {"reply": result}
            if action == "page":
                suffix = _bridge_text(payload, "suffix", 200)
                method = str(payload.get("method") or "GET").upper()
                if method not in ("GET", "POST"):
                    raise ValueError("不支持的请求方法。")
                if not suffix or "/" in suffix or not suffix.replace("_", "").isalnum():
                    raise ValueError("页面接口路径不合法。")
                params = payload.get("params") or {}
                data = payload.get("data")
                if not isinstance(params, dict):
                    raise ValueError("参数须为对象。")
                path = f"{PAGE_API_PREFIX}/{suffix}"
                return {
                    "data": await self.dashboard_locked(method, path, params, data)
                }
            if action == "tool_result":
                safe_name = re.sub(r"[^a-zA-Z0-9_.-]", "_", name)[:40] or "tool"
                arguments = _bridge_text(payload, "arguments", 300)
                output = _bridge_text(payload, "output", 200000)
                event_id = self.plugin._record_local_tool(
                    event,
                    SimpleNamespace(name=safe_name),
                    arguments,
                    SimpleNamespace(content=output),
                )
                return {"ok": bool(event_id)}
            raise KeyError("unknown memory operation")

    def pilot_owner(self, payload):
        """Trusted owner control plane for preview/approve/revoke (not an LLM tool)."""
        pilot = getattr(self.plugin, "pilot", None)
        if pilot is None:
            raise KeyError("pilot disabled")
        action = payload.get("action")
        sid = payload.get("session_id", "")
        if not isinstance(sid, str):
            raise ValueError("session_id 无效")
        if action == "preview":
            return pilot.owner_preview(sid, payload.get("progress", ""), int(payload.get("ttl", 300)))
        if action == "approve":
            return pilot.owner_approve(sid, payload.get("preview_id", ""))
        if action == "revoke":
            return pilot.owner_revoke(sid)
        raise ValueError("unknown owner action")

    async def _model_reply(self, model, event, messages):
        for step in range(5):
            message = await model.complete(
                messages, self.tool_specs if step < 4 else None, use_system_prompt=True
            )
            calls = message.get("tool_calls") or []
            if not calls:
                content = message.get("content") or ""
                if not content.strip():
                    raise ModelError("聊天模型未返回正文。")
                return content
            if step == 4 or len(calls) > 8:
                break
            parsed = [self._parse_tool_call(call) for call in calls]
            if len({call[0] for call in parsed}) != len(parsed):
                raise ModelError("模型返回了重复的记忆工具调用。")
            messages.append(
                {
                    "role": "assistant",
                    "content": message.get("content"),
                    "tool_calls": calls,
                }
            )
            for call_id, name, raw_args in parsed:
                async with self.lock:
                    result = await self._call_tool(event, name, raw_args)
                messages.append(
                    {"role": "tool", "tool_call_id": call_id, "content": result}
                )
        raise ModelError("本轮达到记忆工具调用上限，请继续对话。")

    @staticmethod
    def _parse_tool_call(call):
        try:
            call_id, name, args = (
                call["id"],
                call["function"]["name"],
                call["function"]["arguments"],
            )
            if not all(isinstance(v, str) and v for v in (call_id, name, args)):
                raise TypeError("invalid tool call")
            return call_id, name, args
        except (KeyError, TypeError):
            raise ModelError("模型返回的记忆工具格式不正确。") from None

    async def _call_tool(self, event, name, raw_args, *, record_evidence=True):
        handler = self.tools.get(name)
        if handler is None:
            return "未知记忆工具。"
        try:
            arguments = json.loads(raw_args)
            if not isinstance(arguments, dict):
                raise TypeError("expected object")
            signature = inspect.signature(handler)
            signature.bind(event, **arguments)
            for key, value in arguments.items():
                expected = signature.parameters[key].annotation
                allowed = (
                    type(value) in (int, float)
                    if expected is float
                    else type(value) is expected
                )
                if (
                    name == "cyrene_record_event"
                    and key == "importance"
                    and isinstance(value, str)
                ):
                    # Earlier clients used the previous string schema for importance.
                    allowed = True
                if not allowed or (isinstance(value, str) and len(value) > 8192):
                    raise ValueError("invalid argument")
        except (TypeError, ValueError):
            return "记忆工具参数无效，请按定义重试。"
        result = "\n".join([part async for part in handler(event, **arguments)])
        if record_evidence:
            await self.plugin.on_tool_respond(
                event,
                SimpleNamespace(name=name),
                arguments,
                SimpleNamespace(content=result),
            )
        return result

    async def dashboard(self, method, path, params, data):
        # Only local token-authenticated requests reach this method. The bridge
        # uses dashboard_locked and cannot dispatch these private endpoints.
        if path == PAGE_API_PREFIX + "/reflection_auto_status":
            if method != "GET":
                raise KeyError(path)
            return self.reflection_auto_status()
        prefix = PAGE_API_PREFIX + "/thinker_"
        if path.startswith(prefix):
            name = path[len(prefix):]
            service = getattr(self, "thinker", None)
            if service is None:
                if method == "GET" and name == "status":
                    return {"enabled": False}
                raise KeyError(path)
            return await service.request(method, name, params, data)
        async with self.lock:
            return await self._dispatch(method, path, params, data)

    async def dashboard_locked(self, method, path, params, data):
        """桥接线程已持锁调用，此处不可再取锁，否则自锁。"""
        return await self._dispatch(method, path, params, data)

    async def _dispatch(self, method, path, params, data):
        handler = self.context.routes.get((method, path))
        if handler is None:
            raise KeyError(path)
        request = self.context.request.set(
            SimpleNamespace(method=method, args=params, get_json=lambda: data)
        )
        try:
            return await handler()
        finally:
            self.context.request.reset(request)

    async def close(self):
        if getattr(self, "reflection_auto", None) is not None:
            await self.reflection_auto.close()
        if getattr(self, "thinker", None) is not None:
            await self.thinker.close()
        pending = list(self.plugin._bg_tasks)
        await self.plugin.terminate()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
