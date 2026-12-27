"""AstrBot transport for the standalone program's memory operations."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import weakref
from functools import wraps
from http.client import HTTPException
from uuid import uuid4
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

BRIDGE_PATH = "/api/v1/astrbot/memory"
TOKEN_ENV = "CYRENE_ASTRBOT_BRIDGE_TOKEN"
UNAVAILABLE = "记忆服务暂时不可用，本次操作未能确认。"
DENIED = "这个入口没有授权使用记忆服务。"
PRIVATE_TYPES = {"friendmessage", "private"}


class MemoryBridgeError(RuntimeError):
    pass


class _Rejected(MemoryBridgeError):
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
        self._share_markers = {}
        self.receipts_enabled = config.get("tool_receipts_enabled") is True
        self._receipts = set()
        self._receipts_closed = False
        self._slots = asyncio.Semaphore(2)

    _RECEIPT_DELAYS = (0, 1, 2, 4, 8, 16)

    def queue_receipt(self, identity, fields, logger):
        """Schedule only the immutable record. No tool callback is retained."""
        if not self.receipts_enabled or self._receipts_closed or len(self._receipts) >= 32:
            logger.warning("[Cyrene Memory] 工具记录队列关闭或已满，本条未确认")
            return None
        key = uuid4().hex
        payload = dict(receipt_id=key, name=fields["name"][:128],
                       arguments=fields["arguments"][:300], output=fields["output"][:200000])
        task = asyncio.create_task(self._deliver_receipt(dict(identity), payload, logger))
        self._receipts.add(task)
        task.add_done_callback(self._receipts.discard)
        return key

    async def _deliver_receipt(self, identity, payload, logger):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 60
        key = payload["receipt_id"]
        for attempt, delay in enumerate(self._RECEIPT_DELAYS):
            if loop.time() + delay >= deadline:
                break
            await asyncio.sleep(delay)
            try:
                async with self._slots:
                    if loop.time() >= deadline:
                        break
                    reply = await self.call(identity, "tool_receipt", **payload)
                if (reply.get("ok") is True and reply.get("receipt_id") == key
                        and type(reply.get("event_id")) is int and reply["event_id"] > 0
                        and type(reply.get("duplicate")) is bool):
                    if attempt:
                        logger.info(f"[Cyrene Memory] 工具记录补送已确认 {key}")
                    return
                break
            except _Rejected:
                break
            except MemoryBridgeError:
                if attempt == 0:
                    logger.warning(f"[Cyrene Memory] 工具记录等待补送 {key}")
            except Exception:
                break
        logger.warning(f"[Cyrene Memory] 工具记录最终未确认 {key}")

    async def close_receipts(self, logger):
        self._receipts_closed = True
        pending = [task for task in self._receipts if not task.done()]
        if pending:
            logger.warning(f"[Cyrene Memory] 插件关闭，仍有 {len(pending)} 条工具记录待确认")
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        self._receipts.clear()

    def remember_share(self, event, status="", ticket=None):
        """Keep a whole-turn shared marker even if event extras are dropped."""
        prev = self.share_state(event)
        marked = bool(prev.get("shared")) or status == "ok" or isinstance(ticket, str) and bool(ticket)
        state = {
            "shared": marked,
            "status": "ok" if status == "ok" else (prev.get("status") or status or ""),
            "ticket": ticket if isinstance(ticket, str) and ticket else prev.get("ticket"),
        }
        if marked and not state["status"]:
            state["status"] = "ok"
        try:
            setattr(event, "_pilot_share_state", state)
        except Exception:
            pass
        try:
            event.set_extra("_pilot_share_status", state["status"])
        except Exception:
            pass
        try:
            if state["ticket"]:
                event.set_extra("_pilot_share_ticket", state["ticket"])
        except Exception:
            pass
        try:
            self._share_markers[id(event)] = (weakref.ref(event), state)
        except Exception:
            try:
                self._share_markers[id(event)] = (lambda: event, state)
            except Exception:
                pass
        if len(self._share_markers) > 512:
            for key, (ref, _) in list(self._share_markers.items()):
                if ref() is None:
                    self._share_markers.pop(key, None)
            while len(self._share_markers) > 512:
                self._share_markers.pop(next(iter(self._share_markers)))
        return state

    def share_state(self, event):
        state = {"shared": False, "status": "", "ticket": None}

        def merge(source):
            if not isinstance(source, dict):
                return
            ticket = source.get("ticket")
            status = source.get("status")
            if source.get("shared") or status == "ok" or isinstance(ticket, str) and ticket:
                state["shared"] = True
            if isinstance(ticket, str) and ticket:
                state["ticket"] = ticket
            if isinstance(status, str) and status:
                state["status"] = status

        entry = self._share_markers.get(id(event))
        if entry is not None and entry[0]() is event:
            merge(entry[1])
        try:
            merge(getattr(event, "_pilot_share_state", None))
        except Exception:
            pass
        for key, name in (("_pilot_share_status", "status"),
                          ("_pilot_share_ticket", "ticket")):
            try:
                value = event.get_extra(key, None)
            except Exception:
                value = None
            if isinstance(value, str) and value:
                merge({name: value, "shared": name == "ticket" or value == "ok"})
        if state["shared"] and not state["status"]:
            state["status"] = "ok"
        return state

    def identity(self, event):
        message_type = event.get_message_type()
        if (
            str(getattr(message_type, "value", message_type)).lower()
            not in PRIVATE_TYPES
        ):
            return None
        platform_id = event.get_platform_id()
        umo = getattr(event, "unified_msg_origin", "")
        # The WSL test bridge keeps the webchat adapter but rewrites the UMO to
        # the designated QQ private route; treat it as that exact QQ platform.
        if isinstance(umo, str) and umo.startswith(self.platform + ":"):
            platform_id = self.platform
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
            data = json.dumps(payload, ensure_ascii=payload.get("action") != "tool_receipt").encode("utf-8")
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
        except HTTPError as exc:
            exc.close()
            if exc.code in (408, 429, 500, 502, 503, 504):
                raise MemoryBridgeError(UNAVAILABLE) from exc
            raise _Rejected(UNAVAILABLE) from exc
        except (URLError, OSError, ValueError, TypeError, HTTPException) as exc:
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
                    if tool and name == "cyrene_read_progress":
                        status = reply.get("share_status")
                        ticket = reply.get("share_ticket")
                        try:
                            client.remember_share(
                                event,
                                status if isinstance(status, str) else "",
                                ticket if isinstance(ticket, str) else None,
                            )
                        except Exception:
                            # Still keep the turn marked if bookkeeping fails.
                            try:
                                event._pilot_share_state = {
                                    "shared": status == "ok" or bool(ticket),
                                    "status": status if isinstance(status, str) else "",
                                    "ticket": ticket if isinstance(ticket, str) else None,
                                }
                            except Exception:
                                pass
                except (KeyError, MemoryBridgeError):
                    result = UNAVAILABLE
            yield result if tool else event.plain_result(result)

        return forward

    return decorate
