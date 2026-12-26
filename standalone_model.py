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


class ModelReply(dict):
    """Preserve the message mapping while keeping diagnostics out of chat history."""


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
        self.local = local
        self.request_timeout = 60
        self.diagnostics = False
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
        if self.diagnostics and not self.local and not self.token.strip():
            raise ModelError("缺少模型密钥，未发送请求")
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = Request(self.endpoint, json.dumps(payload).encode("utf-8"), headers)
        try:
            with build_opener(_NoRedirect).open(request, timeout=self.request_timeout) as response:
                body = response.read(2_000_001)
            if len(body) > 2_000_000:
                raise ModelError("模型返回内容过大。")
            envelope = json.loads(body)
            choice = envelope["choices"][0]
            message = choice["message"]
            if not isinstance(message, dict):
                raise TypeError("invalid message")
            if not isinstance(message.get("content"), (str, type(None))):
                raise TypeError("invalid content")
            if not isinstance(message.get("tool_calls"), (list, type(None))):
                raise TypeError("invalid tool calls")
            if not self.diagnostics:
                return message
            from .thinker.metrics import counts, identifier

            result = ModelReply(message)
            result.info = {
                "request_id": identifier(response.headers.get("x-request-id")),
                "response_id": identifier(envelope.get("id")),
                "provider_model": identifier(envelope.get("model")),
                "finish_reason": identifier(choice.get("finish_reason")),
                "usage": counts(envelope.get("usage")),
                "http_status": response.status,
            }
            return result
        except HTTPError as exc:
            error = ModelError(f"模型请求失败（HTTP {exc.code}）。")
            if self.diagnostics:
                from .thinker.metrics import identifier

                retry = exc.headers.get("Retry-After", "")
                error.info = {
                    "http_status": exc.code,
                    "request_id": identifier(exc.headers.get("x-request-id")),
                    "retry_after": int(retry) if retry.isascii() and retry.isdigit() and len(retry) <= 8 else None,
                }
            exc.close()
            raise error from None
        except (URLError, TimeoutError, OSError):
            error = ModelError("模型连接失败或超时。")
            error.info = {"connection_failed": True}
            raise error from None
        except (ValueError, KeyError, IndexError, TypeError):
            raise ModelError("模型返回格式不正确。") from None
