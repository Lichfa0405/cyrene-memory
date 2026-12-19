"""Talk to a configured OpenAI-compatible chat model."""

from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .standalone_host import LLMResponse


class ModelError(RuntimeError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ChatModel:
    def __init__(self, name, config):
        self.name = name
        self.model = config["model"]
        self.system_prompt = config.get("system_prompt", "")
        self.token = os.environ.get(
            config.get("api_key_env", "CYRENE_MODEL_API_KEY"), ""
        )
        base = config["base_url"].rstrip("/")
        url = urlsplit(base)
        local = url.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            (url.scheme != "https" and not (url.scheme == "http" and local))
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError(
                "模型地址须为 HTTPS，或本机 HTTP，且不带凭据、查询参数或片段。"
            )
        self.endpoint = base + "/chat/completions"

    def meta(self):
        return SimpleNamespace(id=self.name)

    async def text_chat(self, *, prompt):
        message = await self.complete([{"role": "user", "content": prompt}])
        return LLMResponse(message.get("content") or "")

    async def complete(self, messages, tools=None, *, use_system_prompt=False):
        if use_system_prompt and self.system_prompt:
            messages = [{"role": "system", "content": self.system_prompt}, *messages]
        payload = {"model": self.model, "messages": messages}
        if tools:
            payload["tools"] = tools
        return await asyncio.to_thread(self._request, payload)

    def _request(self, payload):
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = Request(self.endpoint, json.dumps(payload).encode("utf-8"), headers)
        try:
            with build_opener(_NoRedirect).open(request, timeout=60) as response:
                body = response.read(2_000_001)
            if len(body) > 2_000_000:
                raise ModelError("模型返回内容过大。")
            message = json.loads(body)["choices"][0]["message"]
            if not isinstance(message, dict):
                raise TypeError("invalid message")
            if not isinstance(message.get("content"), (str, type(None))):
                raise TypeError("invalid content")
            if not isinstance(message.get("tool_calls"), (list, type(None))):
                raise TypeError("invalid tool calls")
            return message
        except HTTPError as exc:
            raise ModelError(f"模型请求失败（HTTP {exc.code}）。") from None
        except (URLError, TimeoutError, OSError):
            raise ModelError("模型连接失败或超时。") from None
        except (ValueError, KeyError, IndexError, TypeError):
            raise ModelError("模型返回格式不正确。") from None
