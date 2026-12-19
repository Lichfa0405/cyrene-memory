"""Core 影子召回：插件仍走老路，Core 在旁边算一遍并记账。

定位
----
这不是接管，是**对照**。插件返回什么完全不受影响；这里只做三件事：
取一条已由插件算好的 query 与候选、问一次 Core、把两边结果做 diff 写进日志。

安装边界
--------
只导入宿主环境里**已安装**的 ``cyrene_mind``。不再向 ``sys.path`` 注入工作区
源码，也不做自动回退：包装没装、装坏、库缺失或初始化失败时直接跳过影子，
老插件照常回复。日志只记异常类型，不记路径、正文或账号标识。

授权私聊
--------
新版本不再使用固定主体。``AstrBotShadowAdapter`` 以「连接实例命名空间 +
发送者」查授权映射，只有私聊、命名空间和身份都命中时才问 Core；未知身份、
未知命名空间、非私聊、缺映射一律跳过。统计走适配器自带的脱敏计数。

开关（config）
--------------
``core_shadow_enable``       默认 False
``core_shadow_db``           Core 库路径
``core_shadow_limit``        每次向 Core 要几条，默认 10
``core_shadow_subject_map``  授权映射 JSON：``{namespace: {actor: subject}}``
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import inspect
import json
import os
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

try:
    from astrbot.api import logger
except ModuleNotFoundError as exc:
    if exc.name != "astrbot":
        raise
    try:
        from .standalone_host import logger
    except ImportError:
        from standalone_host import logger

_DEFAULT_DB = "/root/astrbot-data/data/cyrene_mind/core.db"
CORE_DIST_NAME = "cyrene-mind"
CORE_EXPECTED_VERSION = "0.1.0"
CORE_EXPECTED_WHEEL_SHA256 = (
    "29076c0a635aac0d158bfa48ec147fc666cfc1cd02dc9135c1fad3e19dd38253"
)


class CoreProvenanceError(RuntimeError):
    """Fixed, redacted reason for rejecting a Core installation."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _redacted_ref(value: Any) -> str:
    """Stable short digest for diagnostics; never the original value."""
    if value is None:
        return "-"
    text = str(value)
    if not text:
        return "-"
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _verify_provenance(module: Any) -> None:
    """Reject modules that did not come from the accepted installed artifact."""
    try:
        dist = importlib.metadata.distribution(CORE_DIST_NAME)
    except importlib.metadata.PackageNotFoundError as exc:
        raise CoreProvenanceError("core_distribution_missing") from exc

    module_file = getattr(module, "__file__", None)
    if not module_file:
        raise CoreProvenanceError("core_module_path_missing")
    try:
        Path(module_file).resolve().relative_to(
            Path(dist.locate_file("")).resolve()
        )
    except (OSError, ValueError) as exc:
        raise CoreProvenanceError("core_module_outside_distribution") from exc

    module_version = getattr(module, "__version__", None)
    if module_version != dist.version:
        raise CoreProvenanceError("core_version_mismatch")
    if dist.version != CORE_EXPECTED_VERSION:
        raise CoreProvenanceError("core_version_unaccepted")

    try:
        direct_url = dist.read_text("direct_url.json")
    except (OSError, ValueError):
        direct_url = None
    if direct_url:
        try:
            payload = json.loads(direct_url)
        except (TypeError, ValueError) as exc:
            raise CoreProvenanceError("core_provenance_unreadable") from exc
        if not isinstance(payload, dict):
            raise CoreProvenanceError("core_provenance_unreadable")
        archive = payload.get("archive_info")
        if archive is None:
            archive = {}
        elif not isinstance(archive, dict):
            raise CoreProvenanceError("core_provenance_unreadable")
        hashes = archive.get("hashes")
        if hashes is None:
            hashes = {}
        elif not isinstance(hashes, dict):
            raise CoreProvenanceError("core_provenance_unreadable")
        artifact_sha = hashes.get("sha256") or ""
        artifact_sha = str(artifact_sha).lower()
        if artifact_sha and artifact_sha != CORE_EXPECTED_WHEEL_SHA256:
            raise CoreProvenanceError("core_artifact_mismatch")


def _verify_api(adapter_cls: Any, build_runtime: Any, legacy_pipeline: Any) -> None:
    """Reject stale modules whose classes cannot serve this plugin's calls."""
    try:
        params = inspect.signature(adapter_cls).parameters
    except (TypeError, ValueError) as exc:
        raise CoreProvenanceError("core_api_uninspectable") from exc
    required = {
        "service",
        "enabled",
        "limit",
        "logger",
        "subject_map",
        "private_only",
    }
    if not required.issubset(params):
        raise CoreProvenanceError("core_api_incompatible")
    for method in ("compare", "failure_counts", "skip_counts"):
        if not callable(getattr(adapter_cls, method, None)):
            raise CoreProvenanceError("core_api_incompatible")
    if not callable(build_runtime) or not callable(legacy_pipeline):
        raise CoreProvenanceError("core_api_incompatible")



def _parse_subject_map(raw: Any) -> dict[str, dict[str, str]] | None:
    """把配置里的授权映射解析成 ``{namespace: {actor: subject}}``。

    配置可以是已经解析好的 dict，也可以是 JSON 文本。任何一层结构不对都返回
    ``None``——适配器在缺映射时会跳过全部事件，这正是我们要的安全默认值。
    """
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        data = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return None
    else:
        return None

    if not isinstance(data, Mapping) or not data:
        return None

    parsed: dict[str, dict[str, str]] = {}
    for namespace, actors in data.items():
        if not isinstance(namespace, str) or not namespace.strip():
            return None
        if not isinstance(actors, Mapping) or not actors:
            return None
        mapped: dict[str, str] = {}
        for actor, subject in actors.items():
            if not isinstance(actor, str) or not actor.strip():
                return None
            if not isinstance(subject, str) or not subject.strip():
                return None
            mapped[actor.strip()] = subject.strip()
        parsed[namespace.strip()] = mapped
    return parsed or None


def precheck_reason(
    enabled: bool,
    subject_map: Mapping[str, Mapping[str, str]] | None,
    message: Any,
) -> str | None:
    """Return a fixed skip reason, or ``None`` when the event may proceed.

    开关、私聊类型、连接实例命名空间与授权映射都在这里判定。原因是常量，
    不含原始 actor、查询或记忆正文；影子与回复接线共用同一道门。
    """
    if not enabled:
        return "switch_off"
    if not isinstance(message, Mapping):
        return "event_fields"
    for required in ("session_id", "sender_id", "sender_name", "content",
                     "timestamp", "message_type"):
        if required not in message or message.get(required) is None:
            return "event_fields"
    message_type = message.get("message_type")
    if message_type not in ("FriendMessage", "private"):
        return "non_private"
    namespace = message.get("host_namespace")
    if not isinstance(namespace, str) or not namespace.strip():
        return "missing_namespace"
    actor = message.get("sender_id")
    if not isinstance(actor, str) or not actor.strip():
        return "event_fields"
    if not isinstance(message.get("session_id"), str) or not message["session_id"].strip():
        return "event_fields"
    if not isinstance(message.get("content"), str) or not message["content"].strip():
        return "event_fields"
    if not subject_map:
        return "no_authorization"
    subjects = subject_map.get(namespace)
    if not isinstance(subjects, Mapping):
        return "no_authorization"
    subject = subjects.get(actor)
    if not isinstance(subject, str) or not subject.strip():
        return "no_authorization"
    return None


class CoreShadow:
    """Hold a lazily built Core runtime and compare recalls against it."""

    def __init__(
        self,
        enabled: bool,
        db_path: str = _DEFAULT_DB,
        limit: int = 10,
        *,
        subject_map: Mapping[str, Mapping[str, str]] | None = None,
        log: Any = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.db_path = db_path
        self.limit = int(limit)
        self.subject_map = subject_map
        # 插件传进来的是 AstrBot 的 logger；未注入时使用同一 astrbot.api logger（独立程序走本地宿主回退）。
        # 没有挂 handler，日志会静默丢掉——影子跑没跑就完全看不见了。
        self._log = log if log is not None else logger
        self._runtime: Any = None
        self._adapter: Any = None
        self._lock = threading.Lock()
        self._init_error: str | None = None
        self.failures: dict[str, int] = {}
        # 未进入 Core 的分支按固定原因计数；键里不含 actor/查询/正文。
        self.skips: dict[str, int] = {}

    # --- lifecycle --------------------------------------------------------

    def _ensure(self) -> bool:
        """Import the installed Core and build the runtime on first use.

        Returns ``False`` when the package is absent, the database is missing or
        initialisation raises. No path injection, no source-tree fallback.
        """
        if self._adapter is not None:
            return True
        if self._init_error is not None:
            return False
        with self._lock:
            if self._adapter is not None:
                return True
            runtime = None
            try:
                import cyrene_mind  # noqa: F401 - 只认宿主已安装的包

                from cyrene_mind.adapters.astrbot_shadow import AstrBotShadowAdapter
                from cyrene_mind.runtime import build_runtime, legacy_pipeline

                # 来源与兼容性先于任何 Runtime 构造。旧模块残留时直接跳过，
                # 不清理进程级 sys.modules；换包请重启宿主进程（见 README）。
                _verify_provenance(cyrene_mind)
                _verify_api(AstrBotShadowAdapter, build_runtime, legacy_pipeline)

                if not self.db_path or not os.path.isfile(self.db_path):
                    raise FileNotFoundError("core db missing")
                runtime = build_runtime(self.db_path, legacy_pipeline())
                adapter = AstrBotShadowAdapter(
                    runtime.service,
                    enabled=True,
                    limit=self.limit,
                    logger=self._log,
                    subject_map=self.subject_map,
                    private_only=True,
                )
                self._runtime = runtime
                self._adapter = adapter
                if self.subject_map is None:
                    self._log.warning(
                        "[Cyrene Memory] Core 影子缺少授权映射，将跳过所有事件"
                    )
                self._log.info("[Cyrene Memory] Core 影子就绪 limit=%d", self.limit)
                return True
            except CoreProvenanceError as exc:
                if runtime is not None:
                    try:
                        runtime.close()
                    except Exception:
                        pass
                self._init_error = exc.code
                self._log.warning(
                    "[Cyrene Memory] Core 影子不可用（不影响主链路）: %s",
                    self._init_error,
                )
                return False
            except Exception as exc:  # noqa: BLE001 - Core 缺席不能拖垮插件
                if runtime is not None:
                    try:
                        runtime.close()
                    except Exception:
                        pass
                # 只记异常类型：消息里可能带库路径或账号标识。
                self._init_error = type(exc).__name__
                self._log.warning(
                    "[Cyrene Memory] Core 影子不可用（不影响主链路）: %s",
                    self._init_error,
                )
                return False

    def close(self) -> None:
        if self._runtime is not None:
            try:
                self._runtime.close()
            except Exception:  # noqa: BLE001 - 关库失败不值得惊动用户
                pass
            self._runtime = None
            self._adapter = None

    def stats(self) -> dict[str, dict[str, int]]:
        """Return redacted failure/skip counters, including pre-Runtime gates."""
        if self._adapter is None:
            return {
                "failures": {},
                "skips": {},
                "precheck_skips": dict(self.skips),
            }
        return {
            "failures": self._adapter.failure_counts(),
            "skips": self._adapter.skip_counts(),
            "precheck_skips": dict(self.skips),
        }

    # --- comparison -------------------------------------------------------

    def _precheck_reason(self, message: Any) -> str | None:
        """兼容旧调用点：判定逻辑见模块级 :func:`precheck_reason`。

        ``build_runtime`` opens SQLite and may touch journal/schema, so every
        non-pilot branch must be rejected before :meth:`_ensure` imports or
        builds Core. The adapter keeps its own checks for defence in depth.
        """
        return precheck_reason(self.enabled, self.subject_map, message)

    def _record_skip(self, reason: str) -> None:
        self.skips[reason] = self.skips.get(reason, 0) + 1

    def compare(
        self,
        message: Mapping[str, Any] | None,
        legacy_texts: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """Run one Core recall for a trusted event mapping and diff it.

        ``message`` carries the fields produced by the plugin's real AstrBot
        event call site. Returns the adapter's redacted log record, or ``None``
        when shadow is off, skipped or failed. Never raises.
        """
        reason = self._precheck_reason(message)
        if reason is not None:
            self._record_skip(reason)
            # 固定原因 + 计数；命名空间/身份只给不可逆短摘要，配置只给规模。
            namespace = (message or {}).get("host_namespace")
            actor = (message or {}).get("sender_id")
            self._log.info(
                "[Cyrene Memory] Core 影子跳过 reason=%s count=%d"
                " ns_ref=%s actor_ref=%s map_ns_count=%d map_actor_count=%d",
                reason,
                self.skips[reason],
                _redacted_ref(namespace),
                _redacted_ref(actor),
                len(self.subject_map) if self.subject_map else 0,
                sum(len(v) for v in (self.subject_map or {}).values()),
            )
            return None
        if not self._ensure():
            return None
        try:
            diff = self._adapter.compare(message, list(legacy_texts or []))
            return diff.to_log_dict() if diff is not None else None
        except Exception as exc:  # noqa: BLE001 - 影子失败只记账
            stage = type(exc).__name__
            self.failures[stage] = self.failures.get(stage, 0) + 1
            self._log.warning("[Cyrene Memory] Core 影子失败 %s", stage)
            return None


def build_from_config(config: dict[str, Any], log: Any = None) -> CoreShadow:
    """Read the switches out of the plugin config, defaulting to off."""
    try:
        limit = int(config.get("core_shadow_limit", 10))
    except (TypeError, ValueError):
        limit = 10
    return CoreShadow(
        enabled=bool(config.get("core_shadow_enable", False)),
        db_path=str(config.get("core_shadow_db", _DEFAULT_DB)),
        limit=limit,
        subject_map=_parse_subject_map(config.get("core_shadow_subject_map")),
        log=log,
    )
