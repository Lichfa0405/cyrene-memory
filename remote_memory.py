"""AstrBot transport for the standalone program's memory operations."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
from functools import wraps
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

BRIDGE_PATH = "/api/v1/astrbot/memory"
TOKEN_ENV = "CYRENE_ASTRBOT_BRIDGE_TOKEN"
UNAVAILABLE = "记忆服务暂时不可用，本次操作未能确认。"
DENIED = "这个入口没有授权使用记忆服务。"
PRIVATE_TYPES = {"friendmessage", "private"}


class MemoryBridgeError(RuntimeError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def bridge_token():
    token = os.environ.get(TOKEN_ENV, "")
    if len(token) < 32 or not token.isascii() or not token.isalnum():
        raise ValueError(f"{TOKEN_ENV} 需要至少 32 个英文字母或数字。")
    return token


class RemoteMemory:
    def __init__(self, config):
        url = urlsplit(config["endpoint"])
        if (
            url.scheme != "http"
            or url.hostname != "127.0.0.1"
            or not url.port
            or url.username
            or url.password
            or url.path not in ("", "/")
            or url.query
            or url.fragment
        ):
            raise ValueError("记忆服务地址须为 http://127.0.0.1:端口。")
        self.endpoint = f"http://127.0.0.1:{url.port}{BRIDGE_PATH}"
        self.token = bridge_token()
        self.platform = config["platform_id"]
        self.platforms = tuple(config.get("platform_ids") or (self.platform,))
        self.actor = config["sender_id"]
        self.actors = tuple(config.get("sender_ids") or (self.actor,))
        if not all(
            isinstance(value, str) and value.strip()
            for value in (self.platform, self.actor)
        ):
            raise ValueError("需配置 QQ 平台实例 ID 和授权账号 ID。")

    def identity(self, event):
        message_type = event.get_message_type()
        if (
            str(getattr(message_type, "value", message_type)).lower()
            not in PRIVATE_TYPES
        ):
            return None
        platform_id = event.get_platform_id()
        if platform_id not in self.platforms or event.get_sender_id() not in self.actors:
            return None
        # ChatUI 会话的发送者恒为 astrbot，只允许它在 webchat 入口生效
        if event.get_sender_id() != self.actor and platform_id != "webchat":
            return None
        session = event.get_session_id()
        if not isinstance(session, str) or not (0 < len(session) <= 256):
            return None
        return {
            "platform_id": platform_id,
            "sender_id": self.actor,
            "session_id": session,
        }

    async def page(self, method, suffix, params=None, data=None):
        """面板请求转发：统一用规范账号，避免视图口径分裂。"""
        result = await self.call(
            {"platform_id": self.platform, "sender_id": self.actor,
             "session_id": "page-api"},
            "page", suffix=suffix, method=method,
            params=params or {}, data=data,
        )
        return (result or {}).get("data")

    async def call(self, identity, action, **fields):
        return await asyncio.to_thread(
            self._post, {**identity, "action": action, **fields}
        )

    def _post(self, payload):
        try:
            data = json.dumps(payload).encode("utf-8")
            request = Request(
                self.endpoint,
                data=data,
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Content-Type": "application/json",
                },
            )
            with build_opener(ProxyHandler({}), _NoRedirect).open(
                request, timeout=8
            ) as response:
                result = json.loads(response.read(2_000_001))
            if not isinstance(result, dict):
                raise TypeError("invalid bridge response")
            return result
        except (URLError, OSError, ValueError, TypeError) as exc:
            raise MemoryBridgeError(UNAVAILABLE) from exc


def via_memory_service(*, tool=False):
    """Route commands and memory tools; keep the original AstrBot registration and signature."""

    def decorate(handler):
        name = handler.__name__
        signature = inspect.signature(handler)

        @wraps(handler)
        async def forward(plugin, event, *args, **kwargs):
            client = getattr(plugin, "remote_memory", None)
            if client is None:
                async for part in handler(plugin, event, *args, **kwargs):
                    yield part
                return
            identity = client.identity(event)
            if identity is None:
                result = DENIED
            else:
                try:
                    if tool:
                        parameters = signature.bind(
                            plugin, event, *args, **kwargs
                        ).arguments
                        arguments = {
                            key: value
                            for key, value in parameters.items()
                            if key not in ("self", "event")
                        }
                        reply = await client.call(
                            identity, "tool", name=name, arguments=arguments
                        )
                    else:
                        parts = event.message_str.strip().split(maxsplit=1)
                        command_args = parts[1] if len(parts) == 2 else ""
                        reply = await client.call(
                            identity, "command", name=name, arguments=command_args
                        )
                    result = reply["reply"]
                except (KeyError, MemoryBridgeError):
                    result = UNAVAILABLE
            yield result if tool else event.plain_result(result)

        return forward

    return decorate
