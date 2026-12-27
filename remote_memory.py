"""AstrBot transport for the standalone program's memory operations."""

from __future__ import annotations

import asyncio
import errno
import inspect
import hashlib
from pathlib import Path
import json
import os
import sqlite3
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
_SOURCE_ACTOR_MISSING = object()


class MemoryBridgeError(RuntimeError):
    pass


class _Rejected(MemoryBridgeError):
    def __init__(self, message, *, status=None):
        super().__init__(message)
        self.status = status


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def bridge_token():
    token = os.environ.get(TOKEN_ENV, "")
    if len(token) < 32 or not token.isascii() or not token.isalnum():
        raise ValueError(f"{TOKEN_ENV} 需要至少 32 个英文字母或数字。")
    return token


class RemoteMemory:
    def __init__(self, config, *, outbox_path=None):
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
        self.durable_requested = config.get("durable_outbox_enabled") is True
        self.outbox = None
        self._outbox_failed = False
        self._outbox_lock = asyncio.Lock()
        self._outbox_wake = asyncio.Event()
        self._outbox_worker = None
        self._outbox_startup = None
        self._outbox_path = outbox_path
        self._outbox_options = {
            "max_records": config.get("durable_outbox_max_records", 1024),
            "max_bytes": config.get("durable_outbox_max_bytes", 16_000_000),
            "max_age": config.get("durable_outbox_max_age", 86400),
            "max_attempts": config.get("durable_outbox_max_attempts", 12),
            "lease_seconds": config.get("durable_outbox_lease_seconds", 30),
            "allowed_tools": config.get("durable_outbox_allowed_tools", []),
            # The configured endpoint and canonical owner are local binding
            # metadata, not credentials. Changes cannot redirect an old queue.
            "binding": hashlib.sha256(json.dumps(
                [self.endpoint, self.actor], ensure_ascii=False).encode("utf-8")
            ).hexdigest(),
        }

    _RECEIPT_DELAYS = (0, 1, 2, 4, 8, 16)

    _OUTBOX_POLL = 2.0

    def start_background(self, logger):
        """Resume even without a new tool callback, when constructed in a loop."""
        if not self.durable_requested or self._receipts_closed or self._outbox_failed:
            return
        if (self._outbox_worker is None and (self._outbox_startup is None
                                             or self._outbox_startup.done())):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                # AstrBot's async initialize() or first request starts it.
                return
            self._outbox_startup = loop.create_task(self._resume_outbox(logger))

    async def _resume_outbox(self, logger):
        # Constructor startup can contend with another process's SQLite lock.
        # Bounded retries resume without a new event; another reload is needed
        # after sustained failures. Never loop forever opening a broken DB.
        for delay in (0, .5, 1, 2, 4, 8):
            if delay:
                await asyncio.sleep(delay)
            if await self.start_receipts(logger):
                return
            if self._outbox_failed or self._receipts_closed:
                return
        self._outbox_failed = True
        logger.warning("[Cyrene Memory] 持久补送启动重试耗尽，需检查队列并重载")

    def _open_outbox(self):
        try:
            from .durable_outbox import DurableOutbox, receipt_policy_fingerprint
        except ImportError:  # top-level imports used by offline tests
            from durable_outbox import DurableOutbox, receipt_policy_fingerprint
        path = self._outbox_path
        if path is None:
            # No CYRENE_DB or hardcoded old paths: this is a NEW independent
            # private SQLite file, not the formal memory DB.
            from astrbot.core.star.star_tools import StarTools
            path = Path(StarTools.get_data_dir("astrbot_plugin_cyrene_memory")) / "tool_outbox" / "receipts.db"
        lease = self._outbox_options["lease_seconds"]
        if type(lease) not in (int, float) or not 10 <= lease <= 600:
            # urllib uses an 8-second socket timeout, not a hard total
            # deadline. Even a long lease cannot exclude all late arrivals.
            raise ValueError("invalid outbox lease")
        policy = receipt_policy_fingerprint(self.platform, self.platforms, self.actor, self.actors)
        return DurableOutbox(Path(path), policy=policy, **self._outbox_options)

    @staticmethod
    def _database_busy(exc):
        if isinstance(exc, sqlite3.OperationalError):
            code = getattr(exc, "sqlite_errorcode", None)
            return type(code) is int and (code & 0xff) in (
                sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        # A core wrapper may categorize an underlying SQLite busy error.
        return getattr(exc, "reason", None) == "database_busy"

    async def _queue_io(self, method, *args):
        """Bounded transient lock retry. Never retry a corrupt/unsafe store."""
        for delay in (0, .05, .15, .3):
            if delay:
                await asyncio.sleep(delay)
            try:
                return await asyncio.to_thread(method, *args)
            except Exception as exc:
                if not self._database_busy(exc) or delay == .3:
                    raise
        raise RuntimeError("unreachable queue retry")

    async def start_receipts(self, logger):
        """Initialize and resume the durable queue only on explicit opt-in."""
        if not self.durable_requested or self._receipts_closed:
            return False
        if not self.receipts_enabled:
            if not self._outbox_failed:
                self._outbox_failed = True
                logger.warning("[Cyrene Memory] 持久补送未启用：工具回执总开关关闭")
            return False
        async with self._outbox_lock:
            if self._receipts_closed or self._outbox_failed:
                return False
            if self.outbox is None:
                try:
                    self.outbox = await self._queue_io(self._open_outbox)
                except Exception as exc:
                    # An empty file can be seen during another process's
                    # initial CREATE; bounded startup recovery only, never
                    # reset or recreate the existing file.
                    transient = self._database_busy(exc) or getattr(exc, "reason", "") == "empty_database"
                    self._outbox_failed = not transient
                    logger.warning(f"[Cyrene Memory] 持久补送库不可用，工具记录未确认；不回退临时队列 ({self._outbox_reason(exc)})")
                    return False
            if self._receipts_closed:
                return False
            if self._outbox_worker is None:
                self._outbox_worker = asyncio.create_task(self._drain_outbox(logger))
        return True

    def _current_receipt_identity(self, identity):
        """Revalidate the exact original local actor and normalized wire route."""
        if not isinstance(identity, dict):
            return False
        sender = identity.get("sender_id")
        source_actor = identity.get("source_actor", sender)
        platform = identity.get("platform_id")
        session = identity.get("session_id")
        if (set(identity) - {"sender_id", "source_actor", "platform_id", "session_id"}
                or sender != self.actor or platform not in self.platforms
                or source_actor not in self.actors
                or (source_actor != self.actor and platform != "webchat")
                or not isinstance(session, str) or not 0 < len(session) <= 256):
            return False
        return True

    async def record_receipt(self, identity, fields, logger, *, source_actor=_SOURCE_ACTOR_MISSING):
        """Persist the completed record before any durable transfer attempt."""
        if not self.durable_requested:
            return self.queue_receipt(identity, fields, logger)
        key = uuid4().hex
        if not await self.start_receipts(logger):
            logger.warning(f"[Cyrene Memory] 工具记录未确认：持久补送不可用 {key}")
            return None
        if (not isinstance(identity, dict) or not isinstance(fields, dict)
                or set(fields) != {"name", "arguments", "output"}):
            logger.warning(f"[Cyrene Memory] 工具记录未确认：字段无效 {key}")
            return None
        local_identity = dict(identity)
        if source_actor is not _SOURCE_ACTOR_MISSING:
            local_identity["source_actor"] = source_actor
        payload = {**fields, "receipt_id": key}
        if not self._current_receipt_identity(local_identity):
            logger.warning(f"[Cyrene Memory] 工具记录未确认：原入口无授权 {key}")
            return None
        try:
            # Pass full strings to core privacy validation before clipping. A
            # forbidden/oversized input is rejected as one record, never silently
            # written or sent through the legacy in-memory path.
            await self._queue_io(self.outbox.enqueue, local_identity, payload)
        except Exception as exc:
            self._warn_outbox(logger, "持久入队失败", key, exc)
            return None
        self._outbox_wake.set()
        return key

    @staticmethod
    def _outbox_reason(exc):
        # Reasons from SQLite/HTTP/filesystem exception text can contain raw
        # content or paths. Only fixed labels.
        reason = getattr(exc, "reason", "")
        allowed = {"capacity_records", "capacity_bytes", "invalid_payload",
                "receipt_conflict", "database", "binding_mismatch", "privacy_denied",
                "sensitive_payload", "unsafe_queue_path", "unsafe_queue_directory",
                "unsafe_queue_file", "unsafe_queue_sidecar", "unsafe_queue_parent",
                "tool_not_approved", "storage_unavailable", "invalid_config",
                "invalid_limits", "invalid_tool_allowlist", "invalid_identity",
                "unsupported_queue_security", "unexpected_queue_file",
                "unsupported_queue_journal", "queue_replaced", "orphan_queue_sidecar",
                "unsupported_secure_delete", "invalid_database_schema",
                "database_replaced", "empty_database", "policy_changed", "configuration_changed", "configuration_mismatch", "configuration_retired", "policy_history_full"}
        if not reason and type(exc).__name__ == "OutboxPrivacyError" and str(exc) in allowed:
            reason = str(exc)
        if RemoteMemory._database_busy(exc):
            return "database_busy"
        code = getattr(exc, "sqlite_errorcode", None)
        if (type(code) is int and (code & 0xff) == sqlite3.SQLITE_FULL
                or isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT)):
            return "storage_full"
        if type(code) is int and (code & 0xff) in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            return "database_corrupt"
        return reason if type(reason) is str and reason in allowed else "queue_error"

    @staticmethod
    def _warn_outbox(logger, context, key, exc):
        logger.warning(f"[Cyrene Memory] 工具记录未确认：{context} {key} ({RemoteMemory._outbox_reason(exc)})")

    async def _send_outbox_lease(self, lease, logger):
        """Only submit an immutable record; never find or invoke a tool."""
        key = lease.receipt_id
        identity, payload = lease.identity, lease.payload
        if not self._current_receipt_identity(identity):
            await self._queue_io(self.outbox.review, lease, "authorization_denied")
            logger.warning(f"[Cyrene Memory] 工具记录未确认：恢复授权拒绝 {key}")
            return
        try:
            try:
                from .outbox_privacy import validate_persistable
            except ImportError:
                from outbox_privacy import validate_persistable
            validate_persistable(identity, payload,
                                allowed_tools=self._outbox_options["allowed_tools"])
        except Exception:
            await self._queue_io(self.outbox.review, lease, "privacy_denied")
            logger.warning(f"[Cyrene Memory] 工具记录未确认：恢复资料保护拒绝 {key}")
            return
        wire_identity = {name: identity[name] for name in ("platform_id", "sender_id", "session_id")}
        async with self._slots:
            if self._receipts_closed or self._outbox_failed:
                return
            if not self._current_receipt_identity(identity):
                await self._queue_io(self.outbox.review, lease, "authorization_denied")
                return
            if not await self._queue_io(self.outbox.is_current, lease):
                logger.warning(f"[Cyrene Memory] 工具记录未确认：旧领取已失效 {key}")
                return
            # A process can still pause after the check; server records are
            # idempotent and settlement checks the lease again.
            if self._receipts_closed:
                return
            try:
                reply = await self.call(wire_identity, "tool_receipt", **payload)
            except _Rejected as exc:
                reason = ("authorization_denied" if exc.status in (401, 403)
                          else "receipt_conflict" if exc.status == 409 else "permanent_rejection")
                await self._queue_io(self.outbox.review, lease, reason)
                logger.warning(f"[Cyrene Memory] 工具记录未确认：服务拒绝 {key}")
                return
            except MemoryBridgeError:
                await self._queue_io(self.outbox.retry, lease, "transport_error")
                logger.warning(f"[Cyrene Memory] 工具记录未确认：等待补送 {key}")
                return
            except Exception:
                await self._queue_io(self.outbox.review, lease, "delivery_unknown")
                logger.warning(f"[Cyrene Memory] 工具记录未确认：送达未知 {key}")
                return
        if not self._valid_receipt(reply, key):
            await self._queue_io(self.outbox.review, lease, "invalid_ack")
            logger.warning(f"[Cyrene Memory] 工具记录未确认：回执不匹配 {key}")
            return
        if await self._queue_io(self.outbox.confirm, lease, reply["event_id"], reply["duplicate"]):
            logger.info(f"[Cyrene Memory] 工具记录补送已确认 {key}")
        else:
            logger.warning(f"[Cyrene Memory] 工具记录未确认：旧领取回执被忽略 {key}")

    async def inspect_receipts(self):
        """Owner-local Python API only; returns payload-free metadata."""
        if self.outbox is None:
            raise MemoryBridgeError("durable queue not open")
        return await self._queue_io(self.outbox.inspect)

    async def reconsider_receipt(self, receipt_id, logger):
        """Owner-local API: request bounded retransmission of an eligible row.

        It cannot execute tools, override a denial or reset attempt counters.
        Never registered as a remote route or model-callable tool.
        """
        if not await self.start_receipts(logger):
            return False
        changed = await self._queue_io(self.outbox.reconsider, receipt_id)
        if changed:
            self._outbox_wake.set()
        return changed

    @staticmethod
    def _valid_receipt(reply, key):
        return (isinstance(reply, dict) and reply.get("ok") is True
                and reply.get("receipt_id") == key
                and type(reply.get("event_id")) is int and 0 < reply["event_id"] < 2**63
                and type(reply.get("duplicate")) is bool)

    async def _drain_outbox(self, logger):
        """One task per client, at most two concurrent requests, bounded per row."""
        busy_streak = 0
        while not self._receipts_closed:
            self._outbox_wake.clear()
            leases = []
            try:
                for _ in range(2):
                    lease = await self._queue_io(self.outbox.claim)
                    if lease is None:
                        break
                    leases.append(lease)
                if leases:
                    results = await asyncio.gather(
                        *(self._send_outbox_lease(lease, logger) for lease in leases),
                        return_exceptions=True)
                    if any(isinstance(r, BaseException) for r in results):
                        # Wait for both siblings before pausing; do not leave
                        # an orphan sender executing after the worker stops.
                        errors = [r for r in results if isinstance(r, BaseException)]
                        raise next((e for e in errors if not self._database_busy(e)), errors[0])
                    busy_streak = 0
                    continue
                busy_streak = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Keep uncertain leases for expiry recovery. Short lock
                # contention is expected with two real processes; bound it.
                if self._database_busy(exc) and busy_streak < 8:
                    busy_streak += 1
                    await asyncio.sleep(min(2, .1 * 2 ** busy_streak))
                    continue
                self._outbox_failed = True
                logger.warning(f"[Cyrene Memory] 持久补送暂停，领取或结算库失败；在途记录未确认 ({self._outbox_reason(exc)})")
                return
            try:
                await asyncio.wait_for(self._outbox_wake.wait(), self._OUTBOX_POLL)
            except asyncio.TimeoutError:
                pass

    def queue_receipt(self, identity, fields, logger):
        """Schedule only the immutable record. No tool callback is retained."""
        if (self.durable_requested or not self.receipts_enabled or self._receipts_closed
                or len(self._receipts) >= 32):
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
                if self._valid_receipt(reply, key):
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
        if self.durable_requested:
            for task in (self._outbox_startup, self._outbox_worker):
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            # A canceled HTTP worker may already have reached the server.
            # Do not release or acknowledge its lease on shutdown.
            if self.outbox is not None:
                try:
                    rows = await asyncio.to_thread(self.outbox.inspect)
                    count = sum(row["state"] != "confirmed" for row in rows)
                    if count:
                        logger.warning(f"[Cyrene Memory] 插件关闭，仍有 {count} 条持久工具记录未确认")
                except Exception:
                    logger.warning("[Cyrene Memory] 插件关闭，持久补送状态未能读取")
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
            raise _Rejected(UNAVAILABLE, status=exc.code) from exc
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
