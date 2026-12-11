"""Stage 3 首版验收：安装包接入 AstrBot 私聊旁路。

编排进程
--------
1. 从本仓库的构件分支取 Core wheel（或使用 --wheel 指定的文件）；
2. 在临时 venv 里只安装该 wheel（``--no-deps``），隔离宿主 site-packages；
3. 用 venv 解释器重新执行本脚本的 ``--worker`` 模式；
4. 汇总检查项、命令、退出码，写入机器可读 JSON。

Worker 只做验收，不碰生产库、不启动 AstrBot：
* 合成临时 Core 库（build_runtime 建表）验证零记忆/事件写入、异常与关停；
* 用桩 AstrBot 模块加载真实 ``main.py``，验证插件真实调用点把可信事件字段
  送到 ``AstrBotShadowAdapter``；
* 验证包缺失、库缺失、初始化失败时优雅跳过；
* 验证日志不含正文、账号标识、会话、命名空间或库路径。

用法::

    python tests/acceptance/stage3_acceptance.py \
        --wheel /path/to/cyrene_mind-0.1.0-py3-none-any.whl \
        --json tests/acceptance/stage3_acceptance_result.json
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.metadata
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
from datetime import UTC, datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_JSON = REPO_ROOT / "tests" / "acceptance" / "stage3_acceptance_result.json"
WHEEL_NAME = "cyrene_mind-0.1.0-py3-none-any.whl"
EXPECTED_WHEEL_SHA256 = (
    "29076c0a635aac0d158bfa48ec147fc666cfc1cd02dc9135c1fad3e19dd38253"
)
CORE_SOURCE_SHA = "f364705be54a2b18bb56f663f73bbefc2baf7648"
ISSUE_URL = "https://github.com/Lichfa0405/astrbot_plugin_cyrene_memory/issues/1"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run_command(argv: list[str], *, cwd: Path | None = None) -> dict:
    proc = subprocess.run(
        argv,
        cwd=str(cwd) if cwd else None,
        text=True,
        capture_output=True,
        check=False,
    )
    return {
        "argv": argv,
        "exit_code": proc.returncode,
        "stdout_tail": proc.stdout[-2000:],
        "stderr_tail": proc.stderr[-2000:],
    }


def resolve_wheel(explicit: str | None) -> Path:
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if path.is_file():
            return path
        raise SystemExit(f"wheel not found: {path}")
    for ref in (
        "s3/artifacts-core-wheel",
        "origin/artifacts/core-wheel-2375b6c1",
    ):
        target = Path(tempfile.mkdtemp(prefix="stage3-wheel-")) / WHEEL_NAME
        proc = subprocess.run(
            ["git", "show", f"{ref}:{WHEEL_NAME}"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            target.write_bytes(proc.stdout)
            return target
    raise SystemExit("wheel not provided and artifact branch is unavailable")


def _table_counts(db_path: Path) -> dict[str, int]:
    tables = (
        "memories",
        "source_refs",
        "events",
        "event_source_refs",
        "profile_snapshots",
        "schema_version",
    )
    counts: dict[str, int] = {}
    conn = sqlite3.connect(db_path)
    try:
        for table in tables:
            try:
                counts[table] = int(
                    conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                )
            except sqlite3.Error:
                counts[table] = -1
    finally:
        conn.close()
    return counts


def _capture_logger(name: str) -> tuple[logging.Logger, list[str]]:
    records: list[str] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    logger = logging.getLogger(f"stage3.acceptance.{name}")
    logger.handlers.clear()
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    handler = _ListHandler()
    handler.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    return logger, records


# ---------------------------------------------------------------------------
# AstrBot stubs
# ---------------------------------------------------------------------------


def install_astrbot_stubs() -> None:
    """Install the minimum AstrBot surface ``main.py`` imports at module load."""

    class _Logger:
        def _noop(self, *args, **kwargs):
            return None

        info = warning = error = debug = exception = _noop

    class _Filter:
        def __getattr__(self, _name: str):
            def factory(*_args, **_kwargs):
                def decorator(func):
                    return func

                return decorator

            return factory

    def module(name: str) -> types.ModuleType:
        mod = types.ModuleType(name)
        sys.modules[name] = mod
        return mod

    root = module("astrbot")
    api = module("astrbot.api")
    event_mod = module("astrbot.api.event")
    provider_mod = module("astrbot.api.provider")
    star_mod = module("astrbot.api.star")

    # page_api only needs a request placeholder at import time.
    quart_mod = module("quart")
    quart_mod.request = object()

    api.logger = _Logger()
    root.api = api

    class AstrMessageEvent:
        pass

    event_mod.AstrMessageEvent = AstrMessageEvent
    event_mod.filter = _Filter()

    components_mod = module("astrbot.api.message_components")

    class Plain:
        def __init__(self, text: str) -> None:
            self.text = text

    class MessageChain:
        def __init__(self, chain=None) -> None:
            self.chain = list(chain or [])

    components_mod.Plain = Plain
    event_mod.MessageChain = MessageChain

    class ProviderRequest:
        pass

    class LLMResponse:
        pass

    provider_mod.ProviderRequest = ProviderRequest
    provider_mod.LLMResponse = LLMResponse

    class Context:
        pass

    class Star:
        def __init__(self, context=None):
            self.context = context

        async def terminate(self):
            return None

    def register(*_args, **_kwargs):
        def decorator(cls):
            return cls

        return decorator

    star_mod.Context = Context
    star_mod.Star = Star
    star_mod.register = register


def load_plugin_module():
    """Load the real ``main.py`` as a package submodule (relative imports work)."""

    package_name = "cyrene_plugin_under_test"
    package = types.ModuleType(package_name)
    package.__path__ = [str(REPO_ROOT)]
    sys.modules[package_name] = package

    import importlib.util

    spec = importlib.util.spec_from_file_location(
        f"{package_name}.main", REPO_ROOT / "main.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class FakeMessageType:
    def __init__(self, value: str) -> None:
        self.value = value


class FakeMessageObject:
    def __init__(self, timestamp: int) -> None:
        self.timestamp = timestamp


class FakeEvent:
    def __init__(
        self,
        *,
        sender_id: str = "actor-1",
        sender_name: str = "Alice",
        session_id: str = "session-1",
        platform_id: str = "instance-1",
        message_type: str = "FriendMessage",
        timestamp: int = 1700000000,
    ) -> None:
        self._sender_id = sender_id
        self._sender_name = sender_name
        self._session_id = session_id
        self._platform_id = platform_id
        self._message_type = message_type
        self.message_obj = FakeMessageObject(timestamp)
        self.unified_msg_origin = f"{platform_id}:{message_type}:{session_id}"
        self.sent: list[str] = []
        self.stopped = False

    async def send(self, message) -> None:
        parts = []
        for component in getattr(message, "chain", []):
            text = getattr(component, "text", None)
            if isinstance(text, str):
                parts.append(text)
        self.sent.append("".join(parts))

    def stop_event(self) -> None:
        self.stopped = True

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_sender_name(self) -> str:
        return self._sender_name

    def get_session_id(self) -> str:
        return self._session_id

    def get_platform_id(self) -> str:
        return self._platform_id

    def get_platform_name(self) -> str:
        return "aiocqhttp"

    def get_message_type(self) -> FakeMessageType:
        return FakeMessageType(self._message_type)


class AstrBotLikeEvent(FakeEvent):
    """Reproduce AstrBot get_sender_id() filtering non-str raw user ids."""

    def __init__(self, raw_actor) -> None:
        super().__init__(sender_id="")
        self.message_obj.sender = types.SimpleNamespace(user_id=raw_actor)

    def get_sender_id(self) -> str:
        sender = getattr(self.message_obj, "sender", None)
        if sender and isinstance(getattr(sender, "user_id", None), str):
            return sender.user_id
        return ""


# ---------------------------------------------------------------------------
# worker checks
# ---------------------------------------------------------------------------


def worker(wheel: Path) -> dict:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    import cyrene_mind
    import cyrene_mind.runtime as core_runtime
    from cyrene_mind.adapters.astrbot_shadow import (
        SKIP_MISSING_NAMESPACE,
        SKIP_NO_RESOLVER,
        SKIP_NON_PRIVATE,
        SKIP_UNKNOWN_ACTOR,
        AstrBotShadowAdapter,
    )
    from cyrene_mind.runtime import build_runtime, legacy_pipeline

    from core_shadow import CoreShadow, _parse_subject_map

    checks: list[dict] = []

    def check(name: str, ok: bool, detail=None) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    namespace = "instance-1"
    actor = "actor-1"
    subject = "subject-1"
    subject_map = {namespace: {actor: subject}}
    message = {
        "session_id": "session-1",
        "sender_id": actor,
        "sender_name": "Alice",
        "content": "synthetic query",
        "timestamp": 1700000000,
        "message_type": "FriendMessage",
        "host_namespace": namespace,
    }

    wheel_sha = sha256_file(wheel)
    artifacts = {
        "wheel": wheel.name,
        "wheel_sha256": wheel_sha,
        "expected_wheel_sha256": EXPECTED_WHEEL_SHA256,
        "wheel_sha256_matches": wheel_sha == EXPECTED_WHEEL_SHA256,
        "core_source_sha": CORE_SOURCE_SHA,
        "module_path": getattr(cyrene_mind, "__file__", None),
        "module_version": getattr(cyrene_mind, "__version__", None),
        "dist_version": importlib.metadata.version("cyrene_mind"),
    }
    check(
        "wheel_sha256_matches_build_record",
        artifacts["wheel_sha256_matches"],
        {"wheel_sha256": wheel_sha, "expected": EXPECTED_WHEEL_SHA256},
    )
    module_path = artifacts["module_path"] or ""
    check(
        "core_imported_from_installed_site_packages",
        "site-packages" in module_path
        and not module_path.startswith(str(REPO_ROOT)),
        {"module_path": module_path, "repo_root": str(REPO_ROOT)},
    )

    tmp = Path(tempfile.mkdtemp(prefix="stage3-core-"))
    db_path = tmp / "core.db"
    runtime = build_runtime(db_path, legacy_pipeline())
    counts_before = _table_counts(db_path)

    log, log_records = _capture_logger("shadow")
    adapter = AstrBotShadowAdapter(
        runtime.service,
        enabled=True,
        limit=5,
        logger=log,
        subject_map=subject_map,
        private_only=True,
    )
    recorded_at = datetime(2026, 12, 6, tzinfo=UTC)
    diff = adapter.compare(message, ["legacy candidate"], recorded_at=recorded_at)
    replay = adapter.compare(message, ["legacy candidate"], recorded_at=recorded_at)
    counts_after = _table_counts(db_path)

    check(
        "shadow_compare_returns_diff",
        diff is not None and diff.subject_id == subject,
        {"subject_id": getattr(diff, "subject_id", None)},
    )
    check(
        "replay_is_deterministic",
        diff is not None and replay is not None and diff.event_id == replay.event_id,
        {"event_id": getattr(diff, "event_id", None)},
    )
    zero_tables = ("memories", "events", "source_refs", "event_source_refs")
    check(
        "zero_memory_and_event_writes",
        all(counts_before[t] == counts_after[t] == 0 for t in zero_tables),
        {"before": counts_before, "after": counts_after},
    )
    check(
        "no_core_writes_on_shadow_recall",
        counts_before == counts_after,
        {"before": counts_before, "after": counts_after},
    )

    log_text = "\n".join(log_records)
    forbidden = [
        "synthetic query",
        actor,
        namespace,
        "session-1",
        "legacy candidate",
        str(db_path),
    ]
    check(
        "shadow_logs_have_no_body_identifier_or_path",
        not any(item in log_text for item in forbidden),
        {"log_records": len(log_records)},
    )

    # exception isolation: recall failure is counted, not raised
    class _BoomService:
        def recall(self, _query):
            raise RuntimeError("boom")

    fail_adapter = AstrBotShadowAdapter(
        _BoomService(),
        enabled=True,
        logger=log,
        subject_map=subject_map,
        private_only=True,
    )
    failed = fail_adapter.compare(message, [])
    check(
        "recall_exception_is_counted_not_raised",
        failed is None and fail_adapter.failure_counts().get("recall") == 1,
        {"failure_counts": fail_adapter.failure_counts()},
    )

    # deliberate skips: Core must never be called
    class _MustNotCall:
        called = 0

        def recall(self, _query):
            self.called += 1
            raise AssertionError("Core must not be called on a skipped event")

    skip_map = {namespace: {actor: subject}}

    def skip_case(name: str, config: dict, expected: str) -> None:
        service = _MustNotCall()
        skip_adapter = AstrBotShadowAdapter(
            service, enabled=True, logger=log, private_only=True, **config
        )
        result = skip_adapter.compare(message, [])
        counts = skip_adapter.skip_counts()
        check(
            f"skip_{name}",
            result is None and counts.get(expected) == 1 and service.called == 0,
            {"skip_counts": counts, "core_calls": service.called},
        )

    skip_case("missing_resolver", {}, SKIP_NO_RESOLVER)
    no_namespace = dict(message)
    no_namespace.pop("host_namespace")
    service = _MustNotCall()
    missing_ns_adapter = AstrBotShadowAdapter(
        service,
        enabled=True,
        logger=log,
        subject_map=skip_map,
        private_only=True,
    )
    result = missing_ns_adapter.compare(no_namespace, [])
    check(
        "skip_missing_namespace",
        result is None
        and missing_ns_adapter.skip_counts().get(SKIP_MISSING_NAMESPACE) == 1
        and service.called == 0,
        {"skip_counts": missing_ns_adapter.skip_counts(), "core_calls": service.called},
    )
    unknown_namespace = dict(message, host_namespace="other-instance")
    service = _MustNotCall()
    unknown_ns_adapter = AstrBotShadowAdapter(
        service,
        enabled=True,
        logger=log,
        subject_map=skip_map,
        private_only=True,
    )
    result = unknown_ns_adapter.compare(unknown_namespace, [])
    check(
        "skip_unknown_namespace",
        result is None
        and unknown_ns_adapter.skip_counts().get(SKIP_UNKNOWN_ACTOR) == 1
        and service.called == 0,
        {"skip_counts": unknown_ns_adapter.skip_counts(), "core_calls": service.called},
    )
    group_message = dict(message, message_type="GroupMessage")
    service = _MustNotCall()
    group_adapter = AstrBotShadowAdapter(
        service,
        enabled=True,
        logger=log,
        subject_map=skip_map,
        private_only=True,
    )
    result = group_adapter.compare(group_message, [])
    check(
        "skip_non_private",
        result is None
        and group_adapter.skip_counts().get(SKIP_NON_PRIVATE) == 1
        and service.called == 0,
        {"skip_counts": group_adapter.skip_counts(), "core_calls": service.called},
    )

    # shutdown: close must release the SQLite connection
    runtime.close()
    closed = bool(getattr(runtime.store, "closed", False))
    try:
        runtime.store._conn.execute("SELECT 1")
        still_open = True
    except sqlite3.ProgrammingError:
        still_open = False
    check(
        "runtime_shutdown_closes_connection",
        closed and not still_open,
        {"store_closed": closed, "connection_usable": still_open},
    )

    # gate before Runtime: skipped first trigger must never build/open Core
    gate_db = tmp / "gate.db"
    build_runtime(gate_db, legacy_pipeline()).close()
    gate_counts_before = _table_counts(gate_db)
    original_build_runtime = core_runtime.build_runtime
    build_calls: list = []

    def spy_build_runtime(*args, **kwargs):
        build_calls.append(args[0] if args else kwargs.get("db_path"))
        return original_build_runtime(*args, **kwargs)

    def first_trigger_case(
        name: str, first_message: dict, *, with_map: bool, expected_reason: str
    ) -> None:
        build_calls.clear()
        core_runtime.build_runtime = spy_build_runtime
        shadow_under_test = None
        try:
            shadow_under_test = CoreShadow(
                enabled=True,
                db_path=str(gate_db),
                limit=5,
                subject_map=subject_map if with_map else None,
                log=log,
            )
            result = shadow_under_test.compare(first_message, ["legacy candidate"])
        finally:
            core_runtime.build_runtime = original_build_runtime
        check(
            name,
            result is None
            and not build_calls
            and shadow_under_test is not None
            and shadow_under_test._runtime is None
            and shadow_under_test._adapter is None
            and shadow_under_test.skips.get(expected_reason) == 1,
            {
                "build_runtime_calls": len(build_calls),
                "precheck_skips": dict(shadow_under_test.skips)
                if shadow_under_test is not None
                else {},
            },
        )
        if shadow_under_test is not None:
            shadow_under_test.close()

    first_trigger_case(
        "gate_group_first_trigger_does_not_build_runtime",
        dict(message, message_type="GroupMessage"),
        with_map=True,
        expected_reason="non_private",
    )
    first_trigger_case(
        "gate_unknown_actor_first_trigger_does_not_build_runtime",
        dict(message, sender_id="actor-unknown"),
        with_map=True,
        expected_reason="no_authorization",
    )
    first_trigger_case(
        "gate_missing_map_first_trigger_does_not_build_runtime",
        message,
        with_map=False,
        expected_reason="no_authorization",
    )
    no_namespace_message = dict(message)
    no_namespace_message.pop("host_namespace")
    first_trigger_case(
        "gate_missing_namespace_first_trigger_does_not_build_runtime",
        no_namespace_message,
        with_map=True,
        expected_reason="missing_namespace",
    )
    first_trigger_case(
        "gate_missing_event_fields_first_trigger_does_not_build_runtime",
        dict(message, content=""),
        with_map=True,
        expected_reason="event_fields",
    )
    build_calls.clear()
    core_runtime.build_runtime = spy_build_runtime
    disabled_shadow = None
    try:
        disabled_shadow = CoreShadow(
            enabled=False,
            db_path=str(gate_db),
            limit=5,
            subject_map=subject_map,
            log=log,
        )
        disabled_result = disabled_shadow.compare(message, ["legacy candidate"])
    finally:
        core_runtime.build_runtime = original_build_runtime
    check(
        "gate_switch_off_first_trigger_does_not_build_runtime",
        disabled_result is None
        and not build_calls
        and disabled_shadow is not None
        and disabled_shadow.skips.get("switch_off") == 1,
        {
            "build_runtime_calls": len(build_calls),
            "precheck_skips": dict(disabled_shadow.skips)
            if disabled_shadow is not None
            else {},
        },
    )
    if disabled_shadow is not None:
        disabled_shadow.close()
    fixed_reasons = {
        "switch_off",
        "event_fields",
        "non_private",
        "missing_namespace",
        "no_authorization",
    }
    check(
        "gate_skip_reasons_are_fixed_redacted_strings",
        all(reason in fixed_reasons for reason in (disabled_shadow.skips if disabled_shadow else {})),
        {"allowed_reasons": sorted(fixed_reasons)},
    )
    check(
        "gate_skipped_triggers_leave_db_untouched",
        _table_counts(gate_db) == gate_counts_before,
        {"before": gate_counts_before, "after": _table_counts(gate_db)},
    )

    build_calls.clear()
    core_runtime.build_runtime = spy_build_runtime
    valid_shadow = None
    try:
        valid_shadow = CoreShadow(
            enabled=True,
            db_path=str(gate_db),
            limit=5,
            subject_map=subject_map,
            log=log,
        )
        valid_result = valid_shadow.compare(message, ["legacy candidate"])
    finally:
        core_runtime.build_runtime = original_build_runtime
    check(
        "gate_valid_private_first_trigger_builds_runtime",
        valid_result is not None
        and len(build_calls) == 1
        and valid_shadow is not None
        and valid_shadow._runtime is not None,
        {"build_runtime_calls": len(build_calls)},
    )
    check(
        "gate_valid_private_first_trigger_keeps_zero_writes",
        _table_counts(gate_db) == gate_counts_before,
        {"before": gate_counts_before, "after": _table_counts(gate_db)},
    )
    if valid_shadow is not None:
        valid_shadow.close()

    # plugin real call site: trusted event fields reach the adapter
    install_astrbot_stubs()
    plugin_module = load_plugin_module()
    plugin = plugin_module.CyreneMemoryPlugin.__new__(
        plugin_module.CyreneMemoryPlugin
    )

    real_adapter_db = tmp / "real-adapter.db"
    build_runtime(real_adapter_db, legacy_pipeline()).close()

    shadow = CoreShadow(
        enabled=True,
        db_path=str(real_adapter_db),
        limit=5,
        subject_map=_parse_subject_map(json.dumps(subject_map)),
        log=log,
    )
    if not shadow._ensure():
        reason = shadow._init_error or "unknown"
        raise AssertionError(f"shadow init failed: {reason}")
    recall_calls: list = []
    shadow._adapter._service.recall = (
        lambda query, *a, **kw: recall_calls.append(query) or ()
    )
    plugin.core_shadow = shadow

    legacy_rows = [{"content": "legacy candidate"}]
    legacy_snapshot = copy.deepcopy(legacy_rows)

    # host boundary: int and str actor of the same identity normalize the same
    normalized_int = plugin._shadow_message_from_event(
        FakeEvent(sender_id=100000000), "synthetic query"
    )
    normalized_str = plugin._shadow_message_from_event(
        FakeEvent(sender_id="100000000"), "synthetic query"
    )
    normalized_bool = plugin._shadow_message_from_event(
        FakeEvent(sender_id=True), "synthetic query"
    )
    raw_int_fallback = plugin._shadow_message_from_event(
        AstrBotLikeEvent(100000000), "synthetic query"
    )
    raw_bool_fallback = plugin._shadow_message_from_event(
        AstrBotLikeEvent(True), "synthetic query"
    )
    check(
        "actor_int_and_str_normalize_to_same_value",
        normalized_int is not None
        and normalized_str is not None
        and normalized_int["sender_id"] == normalized_str["sender_id"] == "100000000",
        {"int_matches_str": True},
    )
    check(
        "actor_bool_is_rejected",
        normalized_bool is not None and normalized_bool["sender_id"] == "",
        {"bool_rejected": True},
    )
    check(
        "astrbot_int_raw_actor_falls_back_and_normalizes",
        raw_int_fallback is not None
        and raw_int_fallback["sender_id"] == "100000000",
        {"int_fallback_matches_str": True},
    )
    check(
        "astrbot_bool_raw_actor_is_rejected",
        raw_bool_fallback is not None and raw_bool_fallback["sender_id"] == "",
        {"bool_rejected": True},
    )

    actor_subject_map = {"instance-1": {"100000000": "subject-1"}}

    def authorized_actor_first_trigger(name: str, actor_value, *, event=None) -> None:
        build_calls.clear()
        core_runtime.build_runtime = spy_build_runtime
        fresh_shadow = None
        try:
            fresh_shadow = CoreShadow(
                enabled=True,
                db_path=str(gate_db),
                limit=5,
                subject_map=actor_subject_map,
                log=log,
            )
            plugin.core_shadow = fresh_shadow
            result = plugin._shadow_compare(
                event if event is not None else FakeEvent(sender_id=actor_value),
                "synthetic query",
                legacy_rows,
            )
        finally:
            core_runtime.build_runtime = original_build_runtime
        check(
            name,
            result is not None
            and len(build_calls) == 1
            and fresh_shadow is not None
            and fresh_shadow._runtime is not None
            and legacy_rows == legacy_snapshot,
            {
                "build_runtime_calls": len(build_calls),
                "legacy_rows_unchanged": legacy_rows == legacy_snapshot,
            },
        )
        if fresh_shadow is not None:
            fresh_shadow.close()

    authorized_actor_first_trigger(
        "gate_authorized_int_actor_first_trigger_builds_runtime", 100000000
    )
    authorized_actor_first_trigger(
        "gate_authorized_str_actor_first_trigger_builds_runtime", "100000000"
    )
    authorized_actor_first_trigger(
        "gate_astrbot_int_actor_first_trigger_builds_runtime",
        None,
        event=AstrBotLikeEvent(100000000),
    )
    plugin.core_shadow = shadow

    event = FakeEvent()
    before_records = len(log_records)
    plugin_result = plugin._shadow_compare(event, "synthetic query", legacy_rows)
    check(
        "plugin_call_site_forwards_trusted_fields",
        bool(recall_calls)
        and recall_calls[0].subject_id == subject
        and recall_calls[0].query == "synthetic query"
        and plugin_result is not None,
        {
            "subject_id": recall_calls[0].subject_id if recall_calls else None,
            "query_chars": len(recall_calls[0].query) if recall_calls else 0,
        },
    )
    check(
        "plugin_call_site_uses_platform_id_not_platform_name",
        bool(recall_calls)
        and shadow._adapter.skip_counts().get("total", 0) == 0,
        {"skip_counts": shadow._adapter.skip_counts()},
    )
    check(
        "plugin_does_not_mutate_legacy_candidates",
        legacy_rows == legacy_snapshot,
        {"legacy_rows": len(legacy_rows)},
    )
    plugin_log_text = "\n".join(log_records[before_records:])
    check(
        "plugin_shadow_logs_have_no_body_or_identifier",
        not any(
            item in plugin_log_text
            for item in ("synthetic query", actor, namespace, "session-1", "legacy candidate")
        ),
        {"new_log_records": len(log_records) - before_records},
    )

    # group event: plugin passes it through, adapter skips, Core not called
    group_recall: list = []
    shadow._adapter._service.recall = (
        lambda query, *a, **kw: group_recall.append(query) or ()
    )
    group_result = plugin._shadow_compare(
        FakeEvent(message_type="GroupMessage"), "synthetic query", legacy_rows
    )
    check(
        "plugin_group_event_is_skipped_before_adapter",
        group_result is None
        and not group_recall
        and shadow._adapter.skip_counts().get("total", 0) == 0
        and shadow.skips.get("non_private") == 1,
        {
            "skip_counts": shadow._adapter.skip_counts(),
            "precheck_skips": dict(shadow.skips),
            "core_calls": len(group_recall),
        },
    )

    # missing package: lazy import fails, shadow skips, no exception
    blocked_db = tmp / "blocked.db"
    build_runtime(blocked_db, legacy_pipeline()).close()
    blocked_shadow = CoreShadow(
        enabled=True,
        db_path=str(blocked_db),
        limit=5,
        subject_map=subject_map,
        log=log,
    )
    plugin.core_shadow = blocked_shadow
    original_module = sys.modules.get("cyrene_mind")
    sys.modules["cyrene_mind"] = None  # type: ignore[assignment]
    try:
        missing_result = plugin._shadow_compare(
            FakeEvent(), "synthetic query", legacy_rows
        )
    finally:
        if original_module is None:
            sys.modules.pop("cyrene_mind", None)
        else:
            sys.modules["cyrene_mind"] = original_module
    check(
        "missing_core_package_skips_shadow",
        missing_result is None and legacy_rows == legacy_snapshot,
        {"init_error": blocked_shadow._init_error},
    )

    # missing database: init failure is graceful and logs no path
    missing_log, missing_records = _capture_logger("missing-db")
    missing_shadow = CoreShadow(
        enabled=True,
        db_path=str(tmp / "does-not-exist.db"),
        limit=5,
        subject_map=subject_map,
        log=missing_log,
    )
    missing_db_result = missing_shadow.compare(message, ["legacy candidate"])
    check(
        "missing_core_db_skips_shadow",
        missing_db_result is None and missing_shadow._init_error == "FileNotFoundError",
        {"init_error": missing_shadow._init_error},
    )
    check(
        "init_failure_log_has_no_db_path",
        not any(str(tmp) in line for line in missing_records),
        {"log_records": len(missing_records)},
    )

    # legacy path remains usable when there is no shadow at all
    plugin.core_shadow = None
    check(
        "no_shadow_means_no_interference",
        plugin._shadow_compare(FakeEvent(), "synthetic query", legacy_rows) is None
        and legacy_rows == legacy_snapshot,
        {},
    )

    # stale module: reject old API without touching global sys.modules
    real_modules = {
        name: mod
        for name, mod in sys.modules.items()
        if name == "cyrene_mind" or name.startswith("cyrene_mind.")
    }
    real_core = real_modules["cyrene_mind"]
    real_runtime_module = real_modules["cyrene_mind.runtime"]
    real_adapter_module = real_modules["cyrene_mind.adapters.astrbot_shadow"]

    class OldAdapter:
        def __init__(self, service, *, enabled=False, limit=10, logger=None):
            self.service = service

    stale_modules = {
        name: types.ModuleType(name)
        for name in (
            "cyrene_mind",
            "cyrene_mind.adapters",
            "cyrene_mind.adapters.astrbot_shadow",
            "cyrene_mind.runtime",
        )
    }
    stale_modules["cyrene_mind"].__file__ = real_core.__file__
    stale_modules["cyrene_mind"].__version__ = real_core.__version__
    stale_modules["cyrene_mind"].__path__ = []
    stale_modules["cyrene_mind"].adapters = stale_modules["cyrene_mind.adapters"]
    stale_modules["cyrene_mind"].runtime = stale_modules["cyrene_mind.runtime"]
    stale_modules["cyrene_mind.adapters"].__path__ = []
    stale_modules["cyrene_mind.adapters"].astrbot_shadow = stale_modules[
        "cyrene_mind.adapters.astrbot_shadow"
    ]
    stale_modules[
        "cyrene_mind.adapters.astrbot_shadow"
    ].AstrBotShadowAdapter = OldAdapter
    stale_build_calls: list = []
    stale_modules["cyrene_mind.runtime"].build_runtime = (
        lambda *a, **kw: stale_build_calls.append(1)
    )
    stale_modules["cyrene_mind.runtime"].legacy_pipeline = (
        real_runtime_module.legacy_pipeline
    )

    for name in real_modules:
        sys.modules.pop(name, None)
    sys.modules.update(stale_modules)
    stale_log, stale_records = _capture_logger("stale-module")
    stale_shadow = None
    try:
        stale_shadow = CoreShadow(
            enabled=True,
            db_path=str(gate_db),
            limit=5,
            subject_map=subject_map,
            log=stale_log,
        )
        stale_result = stale_shadow.compare(message, ["legacy candidate"])
        stale_preserved = all(
            sys.modules.get(name) is mod for name, mod in stale_modules.items()
        )
    finally:
        for name in list(sys.modules):
            if name == "cyrene_mind" or name.startswith("cyrene_mind."):
                sys.modules.pop(name, None)
        sys.modules.update(real_modules)
    check(
        "stale_module_skipped_without_global_purge",
        stale_result is None
        and stale_shadow is not None
        and stale_shadow._init_error == "core_api_incompatible"
        and stale_shadow._runtime is None
        and not stale_build_calls
        and stale_preserved,
        {
            "init_error": getattr(stale_shadow, "_init_error", None),
            "build_runtime_calls": len(stale_build_calls),
            "modules_preserved": stale_preserved,
        },
    )
    if stale_shadow is not None:
        stale_shadow.close()

    # constructor mid-failure: local runtime must be closed, modules untouched
    class BoomAdapter:
        def __init__(
            self,
            service,
            *,
            enabled=False,
            limit=10,
            logger=None,
            subject_map=None,
            subject_resolver=None,
            private_only=False,
        ):
            raise TypeError("constructor boom")

        def compare(self, *_a, **_kw):
            return None

        def failure_counts(self):
            return {}

        def skip_counts(self):
            return {}

    class FakeRuntime:
        def __init__(self):
            self.service = object()
            self.closed = False
            self.close_calls = 0

        def close(self):
            self.closed = True
            self.close_calls += 1

    fake_runtime = FakeRuntime()
    real_build_runtime = real_runtime_module.build_runtime
    real_adapter_cls = real_adapter_module.AstrBotShadowAdapter
    real_runtime_module.build_runtime = lambda *a, **kw: fake_runtime
    real_adapter_module.AstrBotShadowAdapter = BoomAdapter
    boom_shadow = None
    try:
        boom_shadow = CoreShadow(
            enabled=True,
            db_path=str(gate_db),
            limit=5,
            subject_map=subject_map,
            log=log,
        )
        boom_result = boom_shadow.compare(message, ["legacy candidate"])
        boom_modules_preserved = sys.modules.get("cyrene_mind") is real_core
    finally:
        real_runtime_module.build_runtime = real_build_runtime
        real_adapter_module.AstrBotShadowAdapter = real_adapter_cls
    check(
        "constructor_failure_closes_runtime_without_purge",
        boom_result is None
        and boom_shadow is not None
        and boom_shadow._init_error == "TypeError"
        and fake_runtime.closed
        and boom_modules_preserved,
        {
            "init_error": getattr(boom_shadow, "_init_error", None),
            "runtime_close_calls": fake_runtime.close_calls,
            "modules_preserved": boom_modules_preserved,
        },
    )
    if boom_shadow is not None:
        boom_shadow.close()

    # provenance: a different artifact hash must be rejected before build
    real_dist = importlib.metadata.distribution("cyrene-mind")
    real_distribution_fn = importlib.metadata.distribution

    class FakeDist:
        version = real_dist.version

        def locate_file(self, part):
            return real_dist.locate_file(part)

        def read_text(self, _name):
            return '{"archive_info":{"hashes":{"sha256":"deadbeef"}}}'

    importlib.metadata.distribution = (
        lambda name=None: FakeDist() if name == "cyrene-mind" else real_distribution_fn(name)
    )
    mismatch_shadow = None
    try:
        mismatch_shadow = CoreShadow(
            enabled=True,
            db_path=str(gate_db),
            limit=5,
            subject_map=subject_map,
            log=log,
        )
        mismatch_result = mismatch_shadow.compare(message, ["legacy candidate"])
    finally:
        importlib.metadata.distribution = real_distribution_fn
    check(
        "artifact_mismatch_skips_shadow",
        mismatch_result is None
        and mismatch_shadow is not None
        and mismatch_shadow._init_error == "core_artifact_mismatch",
        {"init_error": getattr(mismatch_shadow, "_init_error", None)},
    )
    if mismatch_shadow is not None:
        mismatch_shadow.close()

    # skip log: fixed reason/count plus non-reversible refs, no raw values
    redaction_log, redaction_records = _capture_logger("skip-redaction")
    redaction_shadow = CoreShadow(
        enabled=True,
        db_path=str(gate_db),
        limit=5,
        subject_map={"instance-secret": {"actor-secret": "subject-secret"}},
        log=redaction_log,
    )
    redaction_result = redaction_shadow.compare(
        dict(
            message,
            message_type="GroupMessage",
            host_namespace="instance-secret",
            sender_id="actor-secret",
        ),
        [],
    )
    redaction_text = "\n".join(redaction_records)
    check(
        "skip_log_has_no_raw_namespace_or_map",
        redaction_result is None
        and "instance-secret" not in redaction_text
        and "actor-secret" not in redaction_text
        and "subject-secret" not in redaction_text
        and "reason=non_private" in redaction_text
        and "ns_ref=sha256:" in redaction_text
        and "actor_ref=sha256:" in redaction_text
        and "map_ns_count=1" in redaction_text
        and "map_actor_count=1" in redaction_text,
        {"log_records": len(redaction_records)},
    )
    redaction_shadow.close()

    # temporary entry probe must be gone
    probe_log, probe_records = _capture_logger("entry-probe")
    plugin_module.logger = probe_log
    plugin.core_shadow = shadow
    plugin._shadow_compare(FakeEvent(), "synthetic query", legacy_rows)
    check(
        "temporary_entry_probe_removed",
        not any("Core 影子入口" in line for line in probe_records),
        {"log_records": len(probe_records)},
    )

    # cleanup
    shadow.close()
    if not blocked_shadow._adapter:
        blocked_shadow.close()
    missing_shadow.close()

    redacted_samples = {
        "precheck_skip_reasons": sorted(
            {
                "switch_off",
                "event_fields",
                "non_private",
                "missing_namespace",
                "no_authorization",
            }
        ),
        "shadow_log_lines": [
            line
            for line in log_records
            if '"event": "shadow_diff"' in line or '"event": "shadow_skip"' in line
        ][:5],
        "skip_log_lines": [
            line for line in log_records if "Core 影子跳过" in line
        ][:5],
    }
    shutil.rmtree(tmp, ignore_errors=True)

    return {
        "artifacts": artifacts,
        "checks": checks,
        "redacted_samples": redacted_samples,
    }


# ---------------------------------------------------------------------------
# orchestrator
# ---------------------------------------------------------------------------


def orchestrator(argv: argparse.Namespace) -> int:
    commands: list[dict] = []
    result_path = Path(argv.json).resolve()
    result_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        wheel = resolve_wheel(argv.wheel)
    except SystemExit as exc:
        result_path.write_text(
            json.dumps(
                {
                    "issue": ISSUE_URL,
                    "result": "blocked",
                    "reason": str(exc),
                    "commands": commands,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        print(f"BLOCKED: {exc}")
        return 2

    workdir = Path(tempfile.mkdtemp(prefix="stage3-accept-"))
    venv_dir = workdir / "venv"
    venv_cmd = [sys.executable, "-m", "venv", str(venv_dir)]
    commands.append(run_command(venv_cmd))
    venv_python = venv_dir / "bin" / "python"
    if not venv_python.is_file():
        venv_python = venv_dir / "Scripts" / "python.exe"

    install_cmd = [
        str(venv_python),
        "-m",
        "pip",
        "install",
        "--no-deps",
        "--disable-pip-version-check",
        str(wheel),
    ]
    commands.append(run_command(install_cmd))

    worker_result_path = workdir / "worker_result.json"
    worker_cmd = [
        str(venv_python),
        str(Path(__file__).resolve()),
        "--worker",
        "--wheel",
        str(wheel),
        "--result",
        str(worker_result_path),
    ]
    worker_run = run_command(worker_cmd, cwd=REPO_ROOT)
    commands.append(worker_run)

    payload: dict = {
        "issue": ISSUE_URL,
        "generated_at": datetime.now(UTC).isoformat(),
        "python": sys.version,
        "venv": str(venv_dir),
        "wheel": str(wheel),
        "commands": commands,
    }
    if worker_result_path.is_file():
        payload.update(json.loads(worker_result_path.read_text(encoding="utf-8")))
    else:
        payload["checks"] = [
            {
                "name": "worker_started",
                "ok": False,
                "detail": {"stderr": worker_run["stderr_tail"]},
            }
        ]

    checks = payload.get("checks", [])
    ok = bool(checks) and all(item["ok"] for item in checks)
    payload["result"] = "pass" if ok else "fail"
    payload["all_checks_passed"] = ok
    result_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    print(f"result: {payload['result']}")
    print(f"checks: {sum(1 for c in checks if c['ok'])}/{len(checks)} passed")
    print(f"json: {result_path}")
    for item in checks:
        mark = "PASS" if item["ok"] else "FAIL"
        print(f"  [{mark}] {item['name']}")
    shutil.rmtree(workdir, ignore_errors=True)
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--wheel", default=None)
    parser.add_argument("--json", default=str(DEFAULT_JSON))
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--result", default=None)
    args = parser.parse_args(argv)

    if args.worker:
        if not args.wheel or not args.result:
            parser.error("--worker requires --wheel and --result")
        try:
            payload = worker(Path(args.wheel))
        except Exception as exc:  # noqa: BLE001 - 验收失败要写机器可读结果
            import traceback

            payload = {
                "artifacts": {},
                "checks": [
                    {
                        "name": "worker_completed",
                        "ok": False,
                        "detail": {
                            "error_type": type(exc).__name__,
                            "traceback_tail": traceback.format_exc()[-4000:],
                        },
                    }
                ],
            }
        Path(args.result).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return 0 if all(item["ok"] for item in payload.get("checks", [])) else 1

    return orchestrator(args)


if __name__ == "__main__":
    raise SystemExit(main())
