"""Stage 3 授权私聊回忆的独立宿主门禁（Issue #6）。

与插件自带的合成验收不同，这个脚本把**真实 AstrBot 4.30.3** 装进临时
venv，用真实的 ``AstrMessageEvent`` / ``ProviderRequest`` / ``LLMResponse``
和真实的 ``call_event_hook`` 派发链路驱动待测插件；Core 策略与模型 provider
都用合成替身，模型调用按次计数。

覆盖
----
* 默认关闭、群聊、未授权主体、provider 异常、旧轮失败后的恢复；
* clarify / blank 请求前直发、模型调用数为 0；
* answer 只把 Core 选中的证据放进回复，引用可回查；
* 同一会话两轮重叠、完成顺序反转时，澄清与作答各归原请求；
* 真实归档 wheel 的 ``build_runtime`` / ``service.recall`` / ``decide_answer``
  入口，在真实宿主钩子上跑 partial 与 blank（不再替身 ``cyrene_mind``）。

证据等级
--------
结果 JSON 会把检查分层，避免把替身结果说成真机结果：

``real_host``
    真实 AstrBot 4.30.3 包、真实事件/请求/响应类型、真实 hook 派发；
``real_wheel``
    从归档构件安装的真实 ``cyrene_mind`` wheel（固定 SHA-256），
    使用其真实 runtime / recall / policy 入口；
``stub``
    合成 Core 策略、合成事件、可计数的假模型 provider；
``pending``
    本次没有执行、需要真机或真实构件才能确认的事项。

边界
----
只使用合成数据、临时 SQLite 和隔离配置；不读写生产插件、生产配置、生产
数据库或真实平台。待测插件通过路径或固定 SHA 指定，运行在临时 worktree；
真实 wheel 只安装到临时目录，不写入宿主 site-packages。

用法
----
::

    python tests/acceptance/stage3_pilot_host_gate.py \
        --plugin-sha <candidate-sha> \
        --expect-sha <candidate-sha> \
        --expect-script-sha <script-blob-sha> \
        --wheel /path/to/cyrene_mind-0.1.0-py3-none-any.whl \
        --json /tmp/stage3_pilot_host_gate_result.json

默认会创建临时 venv 并安装 ``astrbot==4.30.3``。已有隔离宿主时可加
``--host-python /path/to/venv/bin/python`` 复用，不再安装。真实 wheel 通过
``--wheel`` 或环境变量 ``CYRENE_CORE_WHEEL`` 提供；缺失、摘要不符或安装失败
都会作为失败项记录，不会静默跳过真实入口。
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import hashlib
import importlib.metadata
import importlib.util
import inspect
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import types
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ISSUE_URL = "https://github.com/Lichfa0405/cyrene-memory/issues/6"
BASELINE_REF = "s3/shadow-wiring-review"
EXPECTED_ASTRBOT = "4.30.3"

NAMESPACE = "host-gate-instance"
ACTOR = "host-gate-actor"
SUBJECT = "host-gate-subject"
SESSION = "host-gate-session"
AUTHORIZED = {NAMESPACE: {ACTOR: SUBJECT}}

LEGACY_MARK = "LEGACY-MEMORY-BLOCK"
SELECTED_ID = "ev-selected"
SELECTED_TEXT = "SYNTHETIC-SELECTED-EVIDENCE"
SELECTED_REF = "core:mem:selected"
UNSELECTED_ID = "ev-unselected"
UNSELECTED_TEXT = "SYNTHETIC-UNSELECTED-EVIDENCE"
UNSELECTED_REF = "core:mem:unselected"

CORE_CITATIONS = {SELECTED_REF: SELECTED_TEXT}

CORE_WHEEL_NAME = "cyrene_mind-0.1.0-py3-none-any.whl"
CORE_WHEEL_SHA256 = "29076c0a635aac0d158bfa48ec147fc666cfc1cd02dc9135c1fad3e19dd38253"
CORE_SELECTED_ID = "mem-selected"
CORE_SELECTED_TEXT = "10月29日（周四）16:00 开班会，地点教西二楼"
CORE_DROPPED_ID = "mem-dropped"
CORE_DROPPED_TEXT = "11月5日（周四）16:00 开班会，地点教西二楼"
CORE_QUERY = "10月29日班会几点开始、带队老师是谁"
CORE_CLARIFY_QUERY = "班会几点开始"
CORE_DATE_QUERY = "10月29日班会几点开始"
CORE_NACHANG_QUERY = "10月29日那场班会几点开始"
CORE_CONFLICT_QUERY = "第二场，10月29日"
CORE_SELECTED_REF = "core:mem-selected"
CORE_DROPPED_REF = "core:mem-dropped"
CORE_SAME_FIRST_ID = "mem-same-first"
CORE_SAME_FIRST_TEXT = "11月5日 09:00 第一场班会，地点教西二楼"
CORE_SAME_FIRST_REF = "core:mem-same-first"
CORE_SAME_SECOND_ID = "mem-same-second"
CORE_SAME_SECOND_TEXT = "11月5日 16:00 第二场班会，地点教西二楼"
CORE_SAME_SECOND_REF = "core:mem-same-second"
CORE_V03_FIRST_ID = "mem-v03-first"
CORE_V03_FIRST_TEXT = "5月20日 09:00 班会，地点教西二楼"
CORE_V03_SECOND_ID = "mem-v03-second"
CORE_V03_SECOND_TEXT = "5月20日 14:00 班会，地点教西二楼"
CORE_V03_THIRD_ID = "mem-v03-third"
CORE_V03_THIRD_TEXT = "6月17日 10:00 班会，地点教西二楼"
CORE_V03_CONFLICT_QUERY = "第二场，6 月 17 日那场"
CORE_V03_DISPLAY = (
    "第 1 场：5 月 20 日 09:00；"
    "第 2 场：5 月 20 日 14:00；"
    "第 3 场：6 月 17 日 10:00"
)
CORE_MISSING_SLOT = "人员（带队老师等）"
CORE_CLARIFY_DISPLAY = (
    "第 1 场：10 月 29 日 16:00；第 2 场：11 月 5 日 16:00"
)
CLARIFY_REASK_TEXT = "请重述具体日期或活动名（例如：5 月 20 日那场）。"

LAYERS_REAL_HOST = "real_astrbot_4.30.3_host"
LAYERS_REAL_WHEEL = "real_cyrene_mind_wheel"
LAYERS_STUB = "stub_core_policy_and_counting_model"
LAYERS_SYNTHETIC = "synthetic_event_and_temp_db"

PENDING = [
    "完整 AstrBot 进程启动、插件目录加载与 WebUI/配置生命周期",
    "真实平台适配器（如 aiocqhttp/QQ）的实际消息投递",
    "真实模型 provider 的回答质量与多轮语义改写",
    "生产配置、生产数据库与真实用户开关",
    "宿主 conversation execution lock 串行化后的排队行为",
]


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(UTC)


def _json_safe(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    return repr(value)


def _run_command(argv: list[str], *, cwd: Path | None = None) -> dict:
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


def _git(repo: Path, *args: str) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        text=True,
        capture_output=True,
        check=False,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def _resolve_commit(repo: Path, ref: str) -> str:
    code, out, err = _git(repo, "rev-parse", f"{ref}^{{commit}}")
    if code != 0 or not out:
        raise SystemExit(f"cannot resolve {ref!r} in {repo}: {err or out}")
    return out


def _script_identity(repo: Path) -> dict[str, Any]:
    """记录本脚本自身的 blob/commit，便于把结果钉到脚本版本。"""
    script = Path(__file__).resolve()
    code, blob, _ = _git(repo, "hash-object", str(script))
    commit_code, commit, _ = _git(repo, "rev-parse", "HEAD")
    try:
        rel = str(script.relative_to(repo))
    except ValueError:
        rel = None
    status_code, status, _ = _git(
        repo, "status", "--porcelain", "--untracked-files=no", "--", rel or str(script)
    )
    return {
        "path": str(script),
        "blob_sha": blob if code == 0 and blob else None,
        "commit": commit if commit_code == 0 and commit else None,
        "dirty": bool(status_code == 0 and status),
    }


def _venv_python(venv_dir: Path) -> Path:
    candidates = (
        venv_dir / "bin" / "python",
        venv_dir / "Scripts" / "python.exe",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def _astrbot_version(python: Path) -> str | None:
    probe = _run_command(
        [
            str(python),
            "-c",
            "import importlib.metadata as m; print(m.version('astrbot'))",
        ]
    )
    if probe["exit_code"] != 0:
        return None
    return probe["stdout_tail"].strip().splitlines()[-1] if probe["stdout_tail"].strip() else None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_core_wheel(args: argparse.Namespace) -> Path | None:
    raw = args.wheel or os.environ.get("CYRENE_CORE_WHEEL")
    if not raw:
        return None
    path = Path(raw).expanduser().resolve()
    if not path.is_file():
        raise SystemExit(f"core wheel not found: {path}")
    return path


def _install_core_wheel(
    python: Path, wheel: Path, target: Path, expected_sha: str
) -> dict[str, Any]:
    """只把 wheel 装进临时 target，不写入宿主 site-packages。

    pip 要求 wheel 文件名符合 PEP 427，先把输入复制成规范名再安装；安装后
    ``direct_url.json`` 记录的摘要仍是规范副本的 sha256，与原构件一致。
    """
    staging = Path(tempfile.mkdtemp(prefix="stage3-core-wheel-")) / CORE_WHEEL_NAME
    shutil.copyfile(wheel, staging)
    target.mkdir(parents=True, exist_ok=True)
    run = _run_command(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-deps",
            "--ignore-installed",
            "--no-index",
            "--target",
            str(target),
            str(staging),
        ]
    )
    return {
        "run": run,
        "installed": (target / "cyrene_mind" / "__init__.py").is_file(),
        "staged_wheel": str(staging),
        "target": str(target),
        "expected_sha256": expected_sha,
    }


# ---------------------------------------------------------------------------
# 编排：准备隔离宿主与待测插件
# ---------------------------------------------------------------------------


def _ensure_host_python(args: argparse.Namespace, repo: Path) -> tuple[Path, list[dict]]:
    commands: list[dict] = []
    if args.host_python:
        # 不要 resolve：venv 的 bin/python 常是 base 解释器的符号链接，
        # 解析掉就会丢失 pyvenv.cfg，worker 里看不到已安装的 astrbot。
        python = Path(args.host_python).expanduser().absolute()
        if not python.is_file():
            raise SystemExit(f"host python not found: {python}")
        return python, commands

    if args.venv:
        venv_dir = Path(args.venv).expanduser().resolve()
    else:
        venv_dir = Path(tempfile.mkdtemp(prefix="stage3-host-venv-")) / "venv"
    python = _venv_python(venv_dir)

    if not python.is_file():
        commands.append(_run_command([sys.executable, "-m", "venv", str(venv_dir)]))
        python = _venv_python(venv_dir)
    if not python.is_file():
        raise SystemExit(f"failed to create virtualenv: {venv_dir}")

    version = _astrbot_version(python)
    if version != EXPECTED_ASTRBOT:
        commands.append(
            _run_command(
                [
                    str(python),
                    "-m",
                    "pip",
                    "install",
                    "--disable-pip-version-check",
                    f"astrbot=={EXPECTED_ASTRBOT}",
                ]
            )
        )
        version = _astrbot_version(python)
    if version != EXPECTED_ASTRBOT:
        raise SystemExit(
            f"isolated host has astrbot {version!r}, expected {EXPECTED_ASTRBOT!r}"
        )
    return python, commands


def _prepare_plugin(
    args: argparse.Namespace, repo: Path
) -> tuple[Path, str | None, list[dict], types.SimpleNamespace | None]:
    commands: list[dict] = []

    if args.plugin_path:
        path = Path(args.plugin_path).expanduser().resolve()
        if not (path / "main.py").is_file():
            raise SystemExit(f"plugin path has no main.py: {path}")
        code, out, _ = _git(path, "rev-parse", "HEAD")
        sha = out if code == 0 and out else None
        return path, sha, commands, types.SimpleNamespace(
            kind="path", path=str(path), worktree=None
        )

    if not (args.plugin_sha or args.plugin_ref):
        raise SystemExit("pass --plugin-path, --plugin-sha or --plugin-ref")

    ref = args.plugin_sha or args.plugin_ref
    sha = _resolve_commit(repo, ref)
    worktree = Path(tempfile.mkdtemp(prefix="stage3-host-candidate-")) / "plugin"
    commands.append(
        _run_command(
            ["git", "worktree", "add", "--detach", str(worktree), sha],
            cwd=repo,
        )
    )
    if not (worktree / "main.py").is_file():
        raise SystemExit(f"candidate worktree has no main.py: {worktree}")
    return worktree, sha, commands, types.SimpleNamespace(
        kind="sha", path=str(worktree), worktree=str(worktree), sha=sha
    )


def _cleanup_worktree(repo: Path, meta: types.SimpleNamespace | None) -> None:
    if meta is None or not getattr(meta, "worktree", None):
        return
    worktree = Path(meta.worktree)
    if worktree.exists():
        _run_command(
            ["git", "worktree", "remove", "--force", str(worktree)], cwd=repo
        )
    shutil.rmtree(worktree.parent, ignore_errors=True)


# ---------------------------------------------------------------------------
# Worker：真实宿主 + 合成替身
# ---------------------------------------------------------------------------


def _install_quiet_logging() -> None:
    logging.basicConfig(level=logging.WARNING)
    for name in (
        "astrbot",
        "astrbot.core",
        "cyrene_memory",
        "cyrene_memory.private_recall",
        "astrbot_plugin_cyrene_memory",
    ):
        logging.getLogger(name).setLevel(logging.WARNING)


def _load_candidate(plugin_path: Path):
    """把待测仓库作为独立包加载，避免与验收脚本所在仓库混在一起。"""
    package_name = "cyrene_host_candidate"
    package = types.ModuleType(package_name)
    package.__path__ = [str(plugin_path)]
    sys.modules[package_name] = package

    spec = importlib.util.spec_from_file_location(
        f"{package_name}.main", plugin_path / "main.py"
    )
    if spec is None or spec.loader is None:
        raise ImportError("cannot create import spec for candidate main.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _base_config(*, pilot_enabled: bool = False) -> dict[str, Any]:
    return {
        "livingmemory_compat": {"enabled": False},
        "memory_injection": {"enabled": True, "max_chars": 800},
        "embedding": {"enabled": False},
        "reflection": {"enabled": False},
        "core_shadow_enable": False,
        "core_recall_pilot_enable": bool(pilot_enabled),
        "core_shadow_subject_map": json.dumps(AUTHORIZED, ensure_ascii=False),
    }


class _QuietLog:
    """只收集插件接线日志，不接宿主的 logging handler。"""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def info(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self.lines.append(msg % args if args else msg)

    def warning(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self.lines.append(msg % args if args else msg)


class CountingModel:
    """可计数的假模型 provider；不联网、不读取真实模型配置。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def text_chat(self, prompt: str | None, *, label: str):
        from astrbot.core.provider.entities import LLMResponse

        self.calls.append({"label": label, "prompt_chars": len(prompt or "")})
        return LLMResponse(
            role="assistant",
            completion_text=f"MODEL-COMPLETION:{label}",
        )

    def count(self, label: str | None = None) -> int:
        if label is None:
            return len(self.calls)
        return sum(1 for item in self.calls if item["label"] == label)


def _make_event(
    text: str,
    *,
    actor: str = ACTOR,
    session_id: str = SESSION,
    namespace: str = NAMESPACE,
    message_type: Any = None,
):
    from astrbot.core.message.components import Plain
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata

    if message_type is None:
        message_type = MessageType.FRIEND_MESSAGE

    message = AstrBotMessage()
    message.type = message_type
    message.sender = MessageMember(user_id=str(actor), nickname="Synthetic")
    message.message = [Plain(text)]
    message.message_str = text
    message.session_id = session_id
    message.self_id = "synthetic-bot"
    message.message_id = str(uuid.uuid4())
    message.raw_message = None
    message.timestamp = 1700000000

    class _Event(AstrMessageEvent):
        def __init__(self) -> None:
            super().__init__(
                text,
                message,
                PlatformMetadata(
                    name="aiocqhttp",
                    description="synthetic isolated host",
                    id=namespace,
                ),
                session_id,
            )
            self.sent_texts: list[str] = []

        async def send(self, payload) -> None:
            self._has_send_oper = True
            self.sent_texts.append(
                "".join(
                    component.text
                    for component in getattr(payload, "chain", [])
                    if isinstance(getattr(component, "text", None), str)
                )
            )

    return _Event()


def _policy(
    decision: str,
    *,
    evidence: list[dict[str, str]] | None = None,
    missing: list[dict[str, Any]] | None = None,
    clarify: str = "",
    blank: str = "",
) -> dict[str, Any]:
    return {
        "decision": decision,
        "evidence": evidence or [],
        "missing": missing or [],
        "render": {"clarify": clarify, "blank": blank},
    }


def _hit(record_id: str, text: str, source_ref: str):
    return types.SimpleNamespace(
        score=1.0,
        memory=types.SimpleNamespace(record_id=record_id, content=text),
        source_refs=(source_ref,),
    )


def _install_recall_query_stub() -> None:
    """只补 ``RecallQuery`` 这一层，让真实 ``CoreRecallProvider`` 可运行。"""
    root = types.ModuleType("cyrene_mind")
    domain = types.ModuleType("cyrene_mind.domain")
    models = types.ModuleType("cyrene_mind.domain.models")

    class RecallQuery:
        def __init__(self, subject_id, query, limit):
            self.subject_id = subject_id
            self.query = query
            self.limit = limit

    models.RecallQuery = RecallQuery
    domain.models = models
    root.domain = domain
    sys.modules.setdefault("cyrene_mind", root)
    sys.modules.setdefault("cyrene_mind.domain", domain)
    sys.modules.setdefault("cyrene_mind.domain.models", models)


def _build_synthetic_core_provider(module):
    """真实 ``CoreRecallProvider`` + 合成召回命中与决策。

    ``_selected_evidence`` / ``_decision_to_policy`` 是候选插件自己的代码；
    这里只替换 Core 的 ``service.recall`` 与 ``decide_answer``。
    """
    _install_recall_query_stub()
    hits = [
        _hit(SELECTED_ID, SELECTED_TEXT, SELECTED_REF),
        _hit(UNSELECTED_ID, UNSELECTED_TEXT, UNSELECTED_REF),
    ]
    seen: dict[str, Any] = {"recall_calls": 0}

    class _Service:
        def recall(self, query):
            seen["recall_calls"] += 1
            seen["query"] = query
            return hits

    def decide(_question, _hits, _reference_time):
        return types.SimpleNamespace(
            kind="answer",
            evidence_ids=(SELECTED_ID,),
            must_state=(),
            ask=None,
        )

    provider = module.private_recall.CoreRecallProvider(
        "unused-synthetic.db",
        decide=decide,
        now=lambda: datetime(2026, 12, 8, tzinfo=UTC),
    )
    provider._service = _Service()
    return provider, seen


def _bind_handlers_like_host(plugin, module_path: str) -> dict[str, Any]:
    """按 StarManager 的方式把装饰器注册的裸函数绑定到当前实例。"""
    from astrbot.core.star.star import star_map
    from astrbot.core.star.star_handler import (
        EventType,
        star_handlers_registry,
    )

    metadata = star_map.get(module_path)
    if metadata is not None:
        metadata.star_cls = plugin

    bound: list[str] = []
    for handler in star_handlers_registry.get_handlers_by_module_name(module_path):
        raw = (
            handler.handler.func
            if isinstance(handler.handler, functools.partial)
            else handler.handler
        )
        handler.handler = functools.partial(raw, plugin)
        bound.append(handler.handler_name)

    request_handlers = [
        item.handler_name
        for item in star_handlers_registry.get_handlers_by_event_type(
            EventType.OnLLMRequestEvent
        )
        if item.handler_module_path == module_path
    ]
    response_handlers = [
        item.handler_name
        for item in star_handlers_registry.get_handlers_by_event_type(
            EventType.OnLLMResponseEvent
        )
        if item.handler_module_path == module_path
    ]
    return {
        "bound": sorted(set(bound)),
        "llm_request_handlers": request_handlers,
        "llm_response_handlers": response_handlers,
        "binding": "functools.partial(raw_handler, plugin_instance)",
    }


async def _run_turn(
    event,
    request,
    model: CountingModel,
    label: str,
    completion_order: list[str],
) -> dict[str, Any]:
    """模拟宿主的 LLM 请求阶段：hook -> （若未停止）模型 -> 响应 hook。"""
    from astrbot.core.pipeline.context_utils import call_event_hook
    from astrbot.core.star.star_handler import EventType

    stopped = await call_event_hook(event, EventType.OnLLMRequestEvent, request)
    if stopped or event.is_stopped():
        completion_order.append(label)
        return {
            "label": label,
            "model_calls": 0,
            "stopped": True,
            "direct_texts": list(event.sent_texts),
            "req_prompt": request.prompt,
            "response_text": None,
        }

    response = await model.text_chat(request.prompt, label=label)
    await call_event_hook(event, EventType.OnLLMResponseEvent, response)
    completion_order.append(label)
    return {
        "label": label,
        "model_calls": 1,
        "stopped": event.is_stopped(),
        "direct_texts": list(event.sent_texts),
        "req_prompt": request.prompt,
        "response_text": getattr(response, "completion_text", "") or "",
    }


async def _run_checks(
    plugin_path: Path,
    plugin_sha: str | None,
    *,
    core_wheel_target: Path | None = None,
    core_wheel_sha256: str | None = None,
) -> dict[str, Any]:
    sys.dont_write_bytecode = True
    if str(plugin_path) not in sys.path:
        sys.path.insert(0, str(plugin_path))

    tmp = Path(tempfile.mkdtemp(prefix="stage3-host-gate-"))
    os.environ["CYRENE_DB"] = str(tmp / "plugin.db")
    _install_quiet_logging()

    checks: list[dict[str, Any]] = []
    layers_by_check: dict[str, list[str]] = {}

    def check(
        name: str,
        ok: bool,
        detail: dict[str, Any] | None = None,
        *,
        layers: list[str] | None = None,
    ) -> None:
        if layers is None:
            layers = [LAYERS_REAL_HOST, LAYERS_SYNTHETIC, LAYERS_STUB]
        layers_by_check[name] = list(layers)
        checks.append(
            {
                "name": name,
                "ok": bool(ok),
                "detail": _json_safe(detail or {}),
                "layers": list(layers),
            }
        )

    import astrbot

    astrbot_version = importlib.metadata.version("astrbot")
    astrbot_path = Path(getattr(astrbot, "__file__", "") or "").resolve()
    host_only = [LAYERS_REAL_HOST]
    check(
        "host_astrbot_version_is_expected",
        astrbot_version == EXPECTED_ASTRBOT,
        {"astrbot_version": astrbot_version, "expected": EXPECTED_ASTRBOT},
        layers=host_only,
    )
    check(
        "host_astrbot_imported_from_isolated_site_packages",
        "site-packages" in astrbot_path.parts and str(plugin_path) not in str(astrbot_path),
        {"astrbot_path": str(astrbot_path), "plugin_path": str(plugin_path)},
        layers=host_only,
    )

    if not (plugin_path / "private_recall.py").is_file():
        check(
            "candidate_has_private_recall_wiring",
            False,
            {"reason": "private_recall.py missing; candidate predates the pilot wiring"},
            layers=host_only,
        )
        return _assemble(checks, layers_by_check, tmp, plugin_sha, astrbot_version, astrbot_path)

    try:
        module = _load_candidate(plugin_path)
    except Exception as exc:  # noqa: BLE001 - 验收失败要写机器可读结果
        import traceback

        check(
            "candidate_plugin_loads_under_real_astrbot",
            False,
            {
                "error_type": type(exc).__name__,
                "traceback_tail": traceback.format_exc()[-3000:],
            },
            layers=host_only,
        )
        return _assemble(checks, layers_by_check, tmp, plugin_sha, astrbot_version, astrbot_path)

    check(
        "candidate_plugin_loads_under_real_astrbot",
        True,
        {"module": module.__name__, "plugin_path": str(plugin_path)},
        layers=host_only,
    )
    check(
        "candidate_has_private_recall_wiring",
        hasattr(module, "private_recall") and hasattr(module, "CyreneMemoryPlugin"),
        {"has_private_recall": hasattr(module, "private_recall")},
        layers=host_only,
    )

    module_path = module.__name__
    config = _base_config()
    plugin = module.CyreneMemoryPlugin(types.SimpleNamespace(), config)
    plugin.name = "astrbot_plugin_cyrene_memory"
    plugin.author = "Lichfa0405"
    plugin.plugin_id = "lichfa0405/astrbot_plugin_cyrene_memory"
    binding = _bind_handlers_like_host(plugin, module_path)
    check(
        "host_registered_and_bound_plugin_hooks",
        binding["llm_request_handlers"] == ["on_llm_request"]
        and binding["llm_response_handlers"] == ["on_llm_response"],
        binding,
        layers=host_only,
    )

    quiet = _QuietLog()
    private_recall = module.private_recall
    legacy_calls = {"count": 0}

    async def legacy_block(user_id, query="", event=None):
        legacy_calls["count"] += 1
        return LEGACY_MARK

    plugin._build_memory_block = legacy_block

    def reset() -> None:
        legacy_calls["count"] = 0
        plugin._pilot_direct.clear()

    def new_pilot(
        provider,
        *,
        enabled: bool = True,
        subject_map=AUTHORIZED,
        now=None,
    ):
        return private_recall.PrivateRecallPilot(
            enabled=enabled,
            subject_map=subject_map,
            provider=provider,
            log=quiet,
            now=now,
        )

    def never_called(counter: dict[str, int]):
        def provider(_request):
            counter["calls"] = counter.get("calls", 0) + 1
            raise AssertionError("provider must not be called for this branch")

        return provider

    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.provider.entities import ProviderRequest

    def make_request(prompt: str = "ORIGINAL") -> Any:
        return ProviderRequest(prompt=prompt, session_id=SESSION)

    # -- 1. 默认关闭 --------------------------------------------------------
    reset()
    plugin.private_pilot = private_recall.build_from_config(
        _base_config(pilot_enabled=False), log=quiet
    )
    event = _make_event("default-off-question")
    request = make_request()
    model = CountingModel()
    outcome = await _run_turn(event, request, model, "default-off", [])
    check(
        "default_off_keeps_legacy_path_and_calls_model",
        plugin.private_pilot.enabled is False
        and model.count() == 1
        and LEGACY_MARK in (request.prompt or "")
        and event.sent_texts == []
        and legacy_calls["count"] == 1
        and plugin.private_pilot.skips.get("switch_off") == 1,
        {
            "pilot_enabled": plugin.private_pilot.enabled,
            "model_calls": model.count(),
            "legacy_calls": legacy_calls["count"],
            "direct_texts": event.sent_texts,
            "skips": plugin.private_pilot.skips,
        },
    )

    # -- 2. 群聊 ------------------------------------------------------------
    reset()
    group_counter: dict[str, int] = {}
    plugin.private_pilot = new_pilot(never_called(group_counter))
    event = _make_event(
        "group-question", message_type=MessageType.GROUP_MESSAGE
    )
    request = make_request()
    model = CountingModel()
    await _run_turn(event, request, model, "group", [])
    check(
        "group_chat_never_enters_pilot",
        group_counter.get("calls", 0) == 0
        and model.count() == 1
        and request.prompt == "ORIGINAL"
        and event.sent_texts == []
        and legacy_calls["count"] == 0,
        {
            "provider_calls": group_counter.get("calls", 0),
            "model_calls": model.count(),
            "req_prompt": request.prompt,
            "direct_texts": event.sent_texts,
            "legacy_calls": legacy_calls["count"],
        },
    )

    # -- 3. 未授权主体 ------------------------------------------------------
    reset()
    unknown_counter: dict[str, int] = {}
    plugin.private_pilot = new_pilot(never_called(unknown_counter))
    event = _make_event("unauthorized-question", actor="host-gate-unknown")
    request = make_request()
    model = CountingModel()
    await _run_turn(event, request, model, "unauthorized", [])
    check(
        "unauthorized_actor_falls_back_before_provider",
        unknown_counter.get("calls", 0) == 0
        and model.count() == 1
        and LEGACY_MARK in (request.prompt or "")
        and plugin.private_pilot.skips.get("no_authorization") == 1,
        {
            "provider_calls": unknown_counter.get("calls", 0),
            "model_calls": model.count(),
            "skips": plugin.private_pilot.skips,
        },
    )

    # -- 4. provider 异常 ---------------------------------------------------
    reset()
    failure_counter: dict[str, int] = {}

    def failing_provider(_request):
        failure_counter["calls"] = failure_counter.get("calls", 0) + 1
        raise RuntimeError("synthetic boom")

    failing_pilot = new_pilot(failing_provider)
    plugin.private_pilot = failing_pilot
    event = _make_event("provider-error-question")
    request = make_request()
    model = CountingModel()
    await _run_turn(event, request, model, "provider-error", [])
    check(
        "provider_exception_falls_back_without_leaking",
        failure_counter.get("calls", 0) == 1
        and model.count() == 1
        and LEGACY_MARK in (request.prompt or "")
        and failing_pilot.failures.get("RuntimeError") == 1
        and plugin._pilot_direct == {},
        {
            "provider_calls": failure_counter.get("calls", 0),
            "model_calls": model.count(),
            "failures": failing_pilot.failures,
            "pilot_direct": dict(plugin._pilot_direct),
        },
    )

    # -- 5. clarify 直发 ----------------------------------------------------
    reset()
    clarify_text = "SYNTHETIC-CLARIFY-DIRECT"
    plugin.private_pilot = new_pilot(
        lambda _r: _policy("clarify", clarify=clarify_text)
    )
    event = _make_event("clarify-question")
    request = make_request("ORIGINAL-CLARIFY")
    model = CountingModel()
    outcome = await _run_turn(event, request, model, "clarify", [])
    check(
        "clarify_is_delivered_directly_with_zero_model_calls",
        model.count() == 0
        and event.is_stopped()
        and event.sent_texts == [clarify_text]
        and request.prompt == "ORIGINAL-CLARIFY"
        and plugin._pilot_direct == {}
        and legacy_calls["count"] == 0,
        {
            "model_calls": model.count(),
            "stopped": event.is_stopped(),
            "direct_texts": event.sent_texts,
            "req_prompt": request.prompt,
            "legacy_calls": legacy_calls["count"],
        },
    )

    # -- 6. blank 直发 ------------------------------------------------------
    reset()
    blank_text = "SYNTHETIC-BLANK-DIRECT"
    plugin.private_pilot = new_pilot(
        lambda _r: _policy("blank", blank=blank_text)
    )
    event = _make_event("blank-question")
    request = make_request("ORIGINAL-BLANK")
    model = CountingModel()
    await _run_turn(event, request, model, "blank", [])
    check(
        "blank_is_delivered_directly_with_zero_model_calls",
        model.count() == 0
        and event.is_stopped()
        and event.sent_texts == [blank_text]
        and request.prompt == "ORIGINAL-BLANK"
        and plugin._pilot_direct == {}
        and legacy_calls["count"] == 0,
        {
            "model_calls": model.count(),
            "stopped": event.is_stopped(),
            "direct_texts": event.sent_texts,
            "req_prompt": request.prompt,
            "legacy_calls": legacy_calls["count"],
        },
    )

    # -- 6b. 真实 Cyrene-Mind wheel 入口 ----------------------------------
    real_wheel_layers = [LAYERS_REAL_HOST, LAYERS_REAL_WHEEL, LAYERS_SYNTHETIC]
    wheel_target = (
        Path(core_wheel_target).resolve()
        if core_wheel_target is not None
        else None
    )
    wheel_ready = bool(
        wheel_target is not None
        and (wheel_target / "cyrene_mind" / "__init__.py").is_file()
    )
    if wheel_ready:
        target_str = str(wheel_target)
        if target_str not in sys.path:
            sys.path.insert(0, target_str)
        for stale in [
            name
            for name in sys.modules
            if name == "cyrene_mind" or name.startswith("cyrene_mind.")
        ]:
            del sys.modules[stale]

        expected_core_sha = (core_wheel_sha256 or CORE_WHEEL_SHA256).lower()
        real_now = datetime(2026, 12, 8, tzinfo=UTC)
        core_db = tmp / "core_wheel.db"
        runtime = None
        try:
            import cyrene_mind
            from cyrene_mind.domain.models import (
                EventEnvelope,
                MemoryKind,
                MemoryRecord,
                RecallQuery,
                SourceRef,
            )
            from cyrene_mind.policy import decide_answer
            from cyrene_mind.runtime import build_runtime, legacy_pipeline

            provenance_error = None
            try:
                module.core_shadow._verify_provenance(cyrene_mind)
            except Exception as exc:  # noqa: BLE001 - 记录原因后继续判失败
                provenance_error = (
                    f"{type(exc).__name__}:{getattr(exc, 'code', '') or exc}"
                )

            dist = importlib.metadata.distribution("cyrene-mind")
            archive_sha = ""
            try:
                direct_url = json.loads(
                    dist.read_text("direct_url.json") or "{}"
                )
                hashes = direct_url.get("archive_info", {}).get("hashes", {})
                archive_sha = str((hashes or {}).get("sha256", "")).lower()
            except Exception:  # noqa: BLE001 - 缺失已在 check 中体现
                archive_sha = ""
            module_file = str(Path(cyrene_mind.__file__).resolve())
            check(
                "real_cyrene_mind_wheel_loaded_from_pinned_artifact",
                provenance_error is None
                and cyrene_mind.__version__ == "0.1.0"
                and dist.version == "0.1.0"
                and archive_sha == expected_core_sha
                and module_file.startswith(str(wheel_target)),
                {
                    "module": module_file,
                    "version": cyrene_mind.__version__,
                    "dist_version": dist.version,
                    "archive_sha256": archive_sha,
                    "expected_sha256": expected_core_sha,
                    "provenance_error": provenance_error,
                    "installed_target": str(wheel_target),
                },
                layers=[LAYERS_REAL_HOST, LAYERS_REAL_WHEEL],
            )

            runtime = build_runtime(core_db, legacy_pipeline())

            def seed(
                target: Any, record_id: str, text: str, event_time: str
            ) -> None:
                refs = (SourceRef(source_system="core", source_id=record_id),)
                target.service.record(
                    memory=MemoryRecord(
                        record_id=record_id,
                        subject_id=SUBJECT,
                        kind=MemoryKind.EPISODIC,
                        content=text,
                        created_at=real_now,
                        source_refs=refs,
                        metadata={"event_time": event_time},
                    ),
                    event=EventEnvelope(
                        event_id=f"event-{record_id}",
                        subject_id=SUBJECT,
                        event_type="message",
                        occurred_at=real_now,
                        recorded_at=real_now,
                        source_refs=refs,
                        payload={"content": text},
                    ),
                    idempotency_key=f"stage3-{record_id}",
                )

            seed(
                runtime,
                CORE_SELECTED_ID,
                CORE_SELECTED_TEXT,
                "2026-10-29T16:00:00+08:00",
            )
            seed(
                runtime,
                CORE_DROPPED_ID,
                CORE_DROPPED_TEXT,
                "2026-11-05T16:00:00+08:00",
            )
            hits = list(
                runtime.service.recall(
                    RecallQuery(subject_id=SUBJECT, query=CORE_QUERY, limit=10)
                )
            )
            decision = decide_answer(CORE_QUERY, hits, real_now)
            clarify_hits = list(
                runtime.service.recall(
                    RecallQuery(
                        subject_id=SUBJECT,
                        query=CORE_CLARIFY_QUERY,
                        limit=10,
                    )
                )
            )
            clarify_decision = decide_answer(
                CORE_CLARIFY_QUERY, clarify_hits, real_now
            )
            date_hits = list(
                runtime.service.recall(
                    RecallQuery(
                        subject_id=SUBJECT, query=CORE_DATE_QUERY, limit=10
                    )
                )
            )
            date_decision = decide_answer(CORE_DATE_QUERY, date_hits, real_now)
            nachang_hits = list(
                runtime.service.recall(
                    RecallQuery(
                        subject_id=SUBJECT,
                        query=CORE_NACHANG_QUERY,
                        limit=10,
                    )
                )
            )
            nachang_decision = decide_answer(
                CORE_NACHANG_QUERY, nachang_hits, real_now
            )
            runtime.close()
            runtime = None

            same_day_db = tmp / "core_same_day.db"
            same_day_runtime = build_runtime(same_day_db, legacy_pipeline())
            try:
                seed(
                    same_day_runtime,
                    CORE_SAME_FIRST_ID,
                    CORE_SAME_FIRST_TEXT,
                    "2026-11-05T09:00:00+08:00",
                )
                seed(
                    same_day_runtime,
                    CORE_SAME_SECOND_ID,
                    CORE_SAME_SECOND_TEXT,
                    "2026-11-05T16:00:00+08:00",
                )
            finally:
                same_day_runtime.close()

            v03_db = tmp / "core_v03.db"
            v03_runtime = build_runtime(v03_db, legacy_pipeline())
            try:
                seed(
                    v03_runtime,
                    CORE_V03_FIRST_ID,
                    CORE_V03_FIRST_TEXT,
                    "2026-05-20T09:00:00+08:00",
                )
                seed(
                    v03_runtime,
                    CORE_V03_SECOND_ID,
                    CORE_V03_SECOND_TEXT,
                    "2026-05-20T14:00:00+08:00",
                )
                seed(
                    v03_runtime,
                    CORE_V03_THIRD_ID,
                    CORE_V03_THIRD_TEXT,
                    "2026-06-17T10:00:00+08:00",
                )
            finally:
                v03_runtime.close()
            hit_ids = [
                getattr(getattr(hit, "memory", None), "record_id", "")
                for hit in hits
            ]
            kind = getattr(
                getattr(decision, "kind", None),
                "value",
                getattr(decision, "kind", ""),
            )
            evidence_ids = tuple(getattr(decision, "evidence_ids", ()) or ())
            must_state = tuple(getattr(decision, "must_state", ()) or ())
            clarify_kind = getattr(
                getattr(clarify_decision, "kind", None),
                "value",
                getattr(clarify_decision, "kind", ""),
            )
            clarify_ask = str(getattr(clarify_decision, "ask", "") or "")
            date_kind = getattr(
                getattr(date_decision, "kind", None),
                "value",
                getattr(date_decision, "kind", ""),
            )
            date_ids = tuple(
                getattr(date_decision, "evidence_ids", ()) or ()
            )
            nachang_kind = getattr(
                getattr(nachang_decision, "kind", None),
                "value",
                getattr(nachang_decision, "kind", ""),
            )
            check(
                "real_cyrene_mind_recall_and_decide_answer_select_expected_evidence",
                CORE_SELECTED_ID in hit_ids
                and CORE_DROPPED_ID in hit_ids
                and kind == "partial"
                and evidence_ids == (CORE_SELECTED_ID,)
                and CORE_MISSING_SLOT in " ".join(must_state),
                {
                    "hit_ids": hit_ids,
                    "decision_kind": kind,
                    "evidence_ids": list(evidence_ids),
                    "must_state": list(must_state),
                    "query": CORE_QUERY,
                    "db": str(core_db),
                },
                layers=real_wheel_layers,
            )

            real_provider = private_recall.CoreRecallProvider(
                str(core_db), limit=10, now=lambda: real_now
            )
            reset()
            plugin.private_pilot = new_pilot(real_provider)
            event = _make_event(CORE_QUERY)
            request = make_request()
            model = CountingModel()
            outcome = await _run_turn(
                event, request, model, "real-wheel-partial", []
            )
            final_text = outcome["response_text"] or ""
            citations = re.findall(r"\[(core:[^\]]+)\]", final_text)
            real_provider.close()
            check(
                "real_cyrene_mind_partial_answer_through_real_host_hooks",
                model.count() == 1
                and CORE_SELECTED_TEXT in (request.prompt or "")
                and CORE_SELECTED_TEXT in final_text
                and CORE_SELECTED_REF in final_text
                and CORE_SELECTED_ID in final_text
                and CORE_DROPPED_TEXT not in (request.prompt or "")
                and CORE_DROPPED_TEXT not in final_text
                and "部分支持" in final_text
                and "还需要确认：" in final_text
                and CORE_MISSING_SLOT in final_text
                and citations == [CORE_SELECTED_REF]
                and event.sent_texts == []
                and plugin._pilot_direct == {}
                and legacy_calls["count"] == 0,
                {
                    "model_calls": model.count(),
                    "direct_texts": event.sent_texts,
                    "citations": citations,
                    "selected_in_prompt": CORE_SELECTED_TEXT in (request.prompt or ""),
                    "dropped_in_prompt": CORE_DROPPED_TEXT in (request.prompt or ""),
                    "dropped_in_response": CORE_DROPPED_TEXT in final_text,
                    "partial_label": "部分支持" in final_text,
                    "missing_slot": CORE_MISSING_SLOT in final_text,
                    "legacy_calls": legacy_calls["count"],
                },
                layers=real_wheel_layers,
            )

            reverse_rows: list[dict[str, Any]] = []
            reverse_error = None
            try:
                conn = sqlite3.connect(str(core_db))
                try:
                    for ref in citations:
                        source_system, _, source_id = ref.partition(":")
                        row = conn.execute(
                            "SELECT m.id, m.subject_id, m.content "
                            "FROM memories AS m "
                            "JOIN source_refs AS r ON r.memory_id = m.id "
                            "WHERE r.source_system = ? AND r.source_id = ?",
                            (source_system, source_id),
                        ).fetchone()
                        reverse_rows.append(
                            {
                                "ref": ref,
                                "record_id": row[0] if row else None,
                                "subject_id": row[1] if row else None,
                                "content": row[2] if row else None,
                            }
                        )
                finally:
                    conn.close()
            except Exception as exc:  # noqa: BLE001 - 记录后判失败
                reverse_error = f"{type(exc).__name__}:{exc}"
            check(
                "real_cyrene_mind_citation_resolves_record_and_subject",
                reverse_error is None
                and citations == [CORE_SELECTED_REF]
                and reverse_rows
                == [
                    {
                        "ref": CORE_SELECTED_REF,
                        "record_id": CORE_SELECTED_ID,
                        "subject_id": SUBJECT,
                        "content": CORE_SELECTED_TEXT,
                    }
                ],
                {
                    "citations": citations,
                    "reverse_rows": reverse_rows,
                    "reverse_error": reverse_error,
                    "db": str(core_db),
                },
                layers=real_wheel_layers,
            )

            real_clarify = private_recall.CoreRecallProvider(
                str(core_db), limit=10, now=lambda: real_now
            )
            reset()
            plugin.private_pilot = new_pilot(real_clarify)
            event = _make_event(CORE_CLARIFY_QUERY)
            request = make_request("ORIGINAL-REAL-WHEEL-CLARIFY")
            model = CountingModel()
            await _run_turn(event, request, model, "real-wheel-clarify", [])
            real_clarify.close()
            check(
                "real_cyrene_mind_clarify_is_direct_with_zero_model_calls",
                clarify_kind == "clarify"
                and bool(clarify_ask)
                and model.count() == 0
                and event.is_stopped()
                and event.sent_texts == [CORE_CLARIFY_DISPLAY]
                and request.prompt == "ORIGINAL-REAL-WHEEL-CLARIFY"
                and plugin._pilot_direct == {}
                and legacy_calls["count"] == 0,
                {
                    "decision_kind": clarify_kind,
                    "clarify_text": clarify_ask,
                    "model_calls": model.count(),
                    "stopped": event.is_stopped(),
                    "direct_texts": event.sent_texts,
                    "req_prompt": request.prompt,
                    "legacy_calls": legacy_calls["count"],
                },
                layers=real_wheel_layers,
            )

            real_overlap = private_recall.CoreRecallProvider(
                str(core_db), limit=10, now=lambda: real_now
            )
            reset()
            answer_entered = asyncio.Event()
            answer_gate = asyncio.Event()

            async def real_overlap_provider(request):
                content = request.get("content")
                if content == CORE_QUERY:
                    answer_entered.set()
                    await answer_gate.wait()
                    return real_overlap(request)
                if content == CORE_CLARIFY_QUERY:
                    return real_overlap(request)
                raise AssertionError(f"unexpected content: {content!r}")

            plugin.private_pilot = new_pilot(real_overlap_provider)
            answer_event = _make_event(CORE_QUERY)
            clarify_event = _make_event(CORE_CLARIFY_QUERY)
            answer_request = make_request("ORIGINAL-REAL-OVERLAP-ANSWER")
            clarify_request = make_request("ORIGINAL-REAL-OVERLAP-CLARIFY")
            model = CountingModel()
            completion_order: list[str] = []
            answer_task = asyncio.create_task(
                _run_turn(
                    answer_event,
                    answer_request,
                    model,
                    "real-overlap-answer",
                    completion_order,
                )
            )
            timed_out = False
            try:
                await asyncio.wait_for(answer_entered.wait(), timeout=5)
                await _run_turn(
                    clarify_event,
                    clarify_request,
                    model,
                    "real-overlap-clarify",
                    completion_order,
                )
                answer_gate.set()
                answer_outcome = await asyncio.wait_for(answer_task, timeout=10)
            except asyncio.TimeoutError:
                timed_out = True
                answer_gate.set()
                if not answer_task.done():
                    answer_task.cancel()
                answer_outcome = {}
            final_answer_text = answer_outcome.get("response_text") or ""
            answer_citations = re.findall(r"\[(core:[^\]]+)\]", final_answer_text)
            real_overlap.close()
            check(
                "real_cyrene_mind_overlap_reversed_completion_keeps_attribution",
                not timed_out
                and completion_order
                == ["real-overlap-clarify", "real-overlap-answer"]
                and model.count("real-overlap-clarify") == 0
                and model.count("real-overlap-answer") == 1
                and clarify_event.sent_texts == [CORE_CLARIFY_DISPLAY]
                and clarify_request.prompt == "ORIGINAL-REAL-OVERLAP-CLARIFY"
                and answer_event.sent_texts == []
                and CORE_SELECTED_TEXT in (answer_request.prompt or "")
                and CORE_SELECTED_TEXT in final_answer_text
                and CORE_SELECTED_REF in final_answer_text
                and CORE_DROPPED_TEXT not in (answer_request.prompt or "")
                and CORE_DROPPED_TEXT not in final_answer_text
                and clarify_ask not in final_answer_text
                and CORE_CLARIFY_DISPLAY not in final_answer_text
                and answer_citations
                and all(ref == CORE_SELECTED_REF for ref in answer_citations)
                and plugin._pilot_direct == {},
                {
                    "completion_order": completion_order,
                    "model_calls_total": model.count(),
                    "model_calls_answer": model.count("real-overlap-answer"),
                    "model_calls_clarify": model.count("real-overlap-clarify"),
                    "clarify_direct_texts": clarify_event.sent_texts,
                    "clarify_req_prompt": clarify_request.prompt,
                    "answer_direct_texts": answer_event.sent_texts,
                    "answer_citations": answer_citations,
                    "answer_has_selected": CORE_SELECTED_TEXT in final_answer_text,
                    "answer_has_clarify_text": clarify_ask in final_answer_text
                    or CORE_CLARIFY_DISPLAY in final_answer_text,
                    "pilot_direct": dict(plugin._pilot_direct),
                    "timed_out": timed_out,
                },
                layers=real_wheel_layers,
            )

            missing_db = tmp / "missing-core.db"
            if missing_db.exists():
                missing_db.unlink()
            real_failure = private_recall.CoreRecallProvider(
                str(missing_db), limit=10, now=lambda: real_now
            )
            reset()
            real_failure_pilot = new_pilot(real_failure)
            plugin.private_pilot = real_failure_pilot
            event = _make_event(CORE_QUERY)
            request = make_request("ORIGINAL-REAL-WHEEL-FAILURE")
            model = CountingModel()
            await _run_turn(event, request, model, "real-wheel-failure", [])
            real_failure.close()
            check(
                "real_cyrene_mind_failure_falls_back_without_leaking",
                model.count() == 1
                and LEGACY_MARK in (request.prompt or "")
                and event.sent_texts == []
                and plugin._pilot_direct == {}
                and real_failure_pilot.failures.get("FileNotFoundError") == 1
                and legacy_calls["count"] == 1,
                {
                    "model_calls": model.count(),
                    "legacy_calls": legacy_calls["count"],
                    "direct_texts": event.sent_texts,
                    "failures": real_failure_pilot.failures,
                    "pilot_direct": dict(plugin._pilot_direct),
                    "missing_db": str(missing_db),
                },
                layers=real_wheel_layers,
            )

            check(
                "real_cyrene_mind_complete_date_query_answers",
                date_kind == "answer"
                and date_ids == (CORE_SELECTED_ID,),
                {
                    "query": CORE_DATE_QUERY,
                    "decision_kind": date_kind,
                    "evidence_ids": list(date_ids),
                },
                layers=real_wheel_layers,
            )
            check(
                "real_cyrene_mind_nachang_query_stalls_at_object_match",
                nachang_kind == "blank",
                {
                    "query": CORE_NACHANG_QUERY,
                    "decision_kind": nachang_kind,
                    "note": "raw Core object matching treats 那场 as extra topic bigrams",
                },
                layers=real_wheel_layers,
            )

            real_nachang = private_recall.CoreRecallProvider(
                str(core_db), limit=10, now=lambda: real_now
            )
            reset()
            plugin.private_pilot = new_pilot(real_nachang)
            event = _make_event(CORE_NACHANG_QUERY)
            request = make_request("ORIGINAL-REAL-NACHANG")
            model = CountingModel()
            nachang_outcome = await _run_turn(
                event, request, model, "real-nachang", []
            )
            nachang_text = nachang_outcome["response_text"] or ""
            real_nachang.close()
            check(
                "real_cyrene_mind_plugin_rewrites_nachang_and_answers",
                model.count() == 1
                and CORE_SELECTED_TEXT in nachang_text
                and CORE_SELECTED_REF in nachang_text
                and CORE_SELECTED_ID in nachang_text
                and CORE_DROPPED_TEXT not in nachang_text
                and event.sent_texts == []
                and plugin._pilot_direct == {}
                and legacy_calls["count"] == 0,
                {
                    "query": CORE_NACHANG_QUERY,
                    "model_calls": model.count(),
                    "direct_texts": event.sent_texts,
                    "citations": re.findall(
                        r"\[(core:[^\]]+)\]", nachang_text
                    ),
                    "legacy_calls": legacy_calls["count"],
                },
                layers=real_wheel_layers,
            )

            real_follow = private_recall.CoreRecallProvider(
                str(core_db), limit=10, now=lambda: real_now
            )
            reset()
            follow_pilot = new_pilot(real_follow)
            plugin.private_pilot = follow_pilot
            clarify_event = _make_event(CORE_CLARIFY_QUERY)
            clarify_request = make_request("ORIGINAL-FOLLOW-CLARIFY")
            clarify_model = CountingModel()
            await _run_turn(
                clarify_event,
                clarify_request,
                clarify_model,
                "real-follow-clarify",
                [],
            )
            second_event = _make_event("第二场")
            second_request = make_request("ORIGINAL-FOLLOW-SECOND")
            second_model = CountingModel()
            second_outcome = await _run_turn(
                second_event,
                second_request,
                second_model,
                "real-follow-second",
                [],
            )
            second_text = second_outcome["response_text"] or ""
            second_citations = re.findall(
                r"\[(core:[^\]]+)\]", second_text
            )
            reverse_second = None
            try:
                conn = sqlite3.connect(str(core_db))
                try:
                    reverse_second = conn.execute(
                        "SELECT m.id, m.subject_id, m.content "
                        "FROM memories AS m "
                        "JOIN source_refs AS r ON r.memory_id = m.id "
                        "WHERE r.source_system = ? AND r.source_id = ?",
                        ("core", CORE_DROPPED_ID),
                    ).fetchone()
                finally:
                    conn.close()
            except Exception:  # noqa: BLE001 - 失败由 check 体现
                reverse_second = None
            real_follow.close()
            check(
                "real_cyrene_mind_second_meeting_followup_cites_original_record",
                clarify_model.count() == 0
                and clarify_event.is_stopped()
                and clarify_event.sent_texts == [CORE_CLARIFY_DISPLAY]
                and follow_pilot.pending_clarifications() == 0
                and second_model.count() == 1
                and CORE_DROPPED_TEXT in second_text
                and CORE_DROPPED_REF in second_text
                and CORE_DROPPED_ID in second_text
                and CORE_SELECTED_TEXT not in second_text
                and second_citations == [CORE_DROPPED_REF]
                and reverse_second == (
                    CORE_DROPPED_ID,
                    SUBJECT,
                    CORE_DROPPED_TEXT,
                )
                and plugin._pilot_direct == {},
                {
                    "clarify_model_calls": clarify_model.count(),
                    "clarify_direct_texts": clarify_event.sent_texts,
                    "second_model_calls": second_model.count(),
                    "second_citations": second_citations,
                    "second_has_dropped": CORE_DROPPED_TEXT in second_text,
                    "second_has_selected": CORE_SELECTED_TEXT in second_text,
                    "reverse_second": reverse_second,
                },
                layers=real_wheel_layers,
            )

            async def _run_clarify_followup(
                followup_text: str, tag: str
            ) -> dict[str, Any]:
                follow_provider = private_recall.CoreRecallProvider(
                    str(core_db), limit=10, now=lambda: real_now
                )
                reset()
                follow_pilot = new_pilot(follow_provider)
                plugin.private_pilot = follow_pilot
                first_event = _make_event(CORE_CLARIFY_QUERY)
                first_model = CountingModel()
                await _run_turn(
                    first_event,
                    make_request(f"ORIGINAL-{tag}-CLARIFY"),
                    first_model,
                    f"{tag}-clarify",
                    [],
                )
                second_event = _make_event(followup_text)
                second_model = CountingModel()
                outcome = await _run_turn(
                    second_event,
                    make_request(f"ORIGINAL-{tag}-SECOND"),
                    second_model,
                    f"{tag}-second",
                    [],
                )
                follow_provider.close()
                text = outcome["response_text"] or ""
                return {
                    "clarify_event": first_event,
                    "clarify_model": first_model,
                    "event": second_event,
                    "model": second_model,
                    "text": text,
                    "citations": re.findall(r"\[(core:[^\]]+)\]", text),
                    "pilot": follow_pilot,
                }

            ordinal_follow = await _run_clarify_followup(
                "第二场班会几点开", "ordinal-full"
            )
            check(
                "real_cyrene_mind_ordinal_full_question_followup_cites_original_record",
                ordinal_follow["clarify_model"].count() == 0
                and ordinal_follow["clarify_event"].sent_texts
                == [CORE_CLARIFY_DISPLAY]
                and ordinal_follow["pilot"].pending_clarifications() == 0
                and ordinal_follow["model"].count() == 1
                and CORE_DROPPED_TEXT in ordinal_follow["text"]
                and CORE_DROPPED_REF in ordinal_follow["text"]
                and CORE_SELECTED_TEXT not in ordinal_follow["text"]
                and ordinal_follow["citations"] == [CORE_DROPPED_REF],
                {
                    "clarify_model_calls": ordinal_follow["clarify_model"].count(),
                    "second_model_calls": ordinal_follow["model"].count(),
                    "second_citations": ordinal_follow["citations"],
                    "second_text": ordinal_follow["text"][:120],
                    "pending": ordinal_follow["pilot"].pending_clarifications(),
                },
                layers=real_wheel_layers,
            )

            combined_follow = await _run_clarify_followup(
                "第二场：11 月 5 日那场班会几点开", "ordinal-date-nachang"
            )
            check(
                "real_cyrene_mind_ordinal_date_nachang_followup_cites_original_record",
                combined_follow["clarify_model"].count() == 0
                and combined_follow["clarify_event"].sent_texts
                == [CORE_CLARIFY_DISPLAY]
                and combined_follow["pilot"].pending_clarifications() == 0
                and combined_follow["model"].count() == 1
                and CORE_DROPPED_TEXT in combined_follow["text"]
                and CORE_DROPPED_REF in combined_follow["text"]
                and CORE_SELECTED_TEXT not in combined_follow["text"]
                and combined_follow["citations"] == [CORE_DROPPED_REF],
                {
                    "clarify_model_calls": combined_follow["clarify_model"].count(),
                    "second_model_calls": combined_follow["model"].count(),
                    "second_citations": combined_follow["citations"],
                    "second_text": combined_follow["text"][:120],
                    "pending": combined_follow["pilot"].pending_clarifications(),
                },
                layers=real_wheel_layers,
            )

            quantity_provider = private_recall.CoreRecallProvider(
                str(core_db), limit=10, now=lambda: real_now
            )
            reset()
            quantity_pilot = new_pilot(quantity_provider)
            plugin.private_pilot = quantity_pilot
            quantity_clarify_event = _make_event(CORE_CLARIFY_QUERY)
            await _run_turn(
                quantity_clarify_event,
                make_request("ORIGINAL-QUANTITY-CLARIFY"),
                CountingModel(),
                "real-quantity-clarify",
                [],
            )
            quantity_event = _make_event("我明天有两个会")
            quantity_model = CountingModel()
            await _run_turn(
                quantity_event,
                make_request("ORIGINAL-QUANTITY"),
                quantity_model,
                "real-quantity",
                [],
            )
            quantity_provider.close()
            quantity_text = "".join(quantity_event.sent_texts)
            check(
                "real_cyrene_mind_ordinary_quantity_does_not_use_clarify_options",
                quantity_clarify_event.sent_texts == [CORE_CLARIFY_DISPLAY]
                and quantity_event.sent_texts
                == [private_recall.DEFAULT_BLANK_TEXT]
                and quantity_model.count() == 0
                and CORE_DROPPED_TEXT not in quantity_text
                and CORE_DROPPED_REF not in quantity_text
                and CORE_SELECTED_TEXT not in quantity_text
                and CORE_SELECTED_REF not in quantity_text
                and quantity_pilot.pending_clarifications() == 0,
                {
                    "clarify_direct_texts": quantity_clarify_event.sent_texts,
                    "quantity_direct_texts": quantity_event.sent_texts,
                    "model_calls": quantity_model.count(),
                    "pending": quantity_pilot.pending_clarifications(),
                },
                layers=real_wheel_layers,
            )

            same_day_provider = private_recall.CoreRecallProvider(
                str(same_day_db), limit=10, now=lambda: real_now
            )
            reset()
            same_day_pilot = new_pilot(same_day_provider)
            plugin.private_pilot = same_day_pilot
            same_day_clarify_event = _make_event(CORE_CLARIFY_QUERY)
            await _run_turn(
                same_day_clarify_event,
                make_request("ORIGINAL-SAME-DAY-CLARIFY"),
                CountingModel(),
                "real-same-day-clarify",
                [],
            )
            same_day_second_event = _make_event("第二场")
            same_day_second_model = CountingModel()
            same_day_outcome = await _run_turn(
                same_day_second_event,
                make_request("ORIGINAL-SAME-DAY-SECOND"),
                same_day_second_model,
                "real-same-day-second",
                [],
            )
            same_day_text = same_day_outcome["response_text"] or ""
            same_day_citations = re.findall(
                r"\[(core:[^\]]+)\]", same_day_text
            )
            same_day_provider.close()
            same_day_display = (
                same_day_clarify_event.sent_texts[0]
                if same_day_clarify_event.sent_texts
                else ""
            )
            check(
                "real_cyrene_mind_same_day_clarify_shows_two_distinguishable_options",
                same_day_display
                == "第 1 场：11 月 5 日 09:00；第 2 场：11 月 5 日 16:00",
                {
                    "clarify_direct_texts": same_day_clarify_event.sent_texts,
                    "expected": (
                        "第 1 场：11 月 5 日 09:00；"
                        "第 2 场：11 月 5 日 16:00"
                    ),
                },
                layers=real_wheel_layers,
            )
            check(
                "real_cyrene_mind_same_day_second_selection_cites_second_evidence",
                same_day_second_model.count() == 1
                and CORE_SAME_SECOND_TEXT in same_day_text
                and CORE_SAME_SECOND_REF in same_day_text
                and CORE_SAME_FIRST_TEXT not in same_day_text
                and CORE_SAME_FIRST_REF not in same_day_text
                and same_day_citations == [CORE_SAME_SECOND_REF]
                and same_day_pilot.pending_clarifications() == 0,
                {
                    "second_model_calls": same_day_second_model.count(),
                    "second_citations": same_day_citations,
                    "second_text": same_day_text[:160],
                    "pending": same_day_pilot.pending_clarifications(),
                },
                layers=real_wheel_layers,
            )

            v03_provider = private_recall.CoreRecallProvider(
                str(v03_db), limit=10, now=lambda: real_now
            )
            v03_calls = {"count": 0}

            async def v03_provider_call(request):
                v03_calls["count"] += 1
                return v03_provider(request)

            reset()
            v03_pilot = new_pilot(v03_provider_call)
            plugin.private_pilot = v03_pilot
            v03_clarify_event = _make_event(CORE_CLARIFY_QUERY)
            await _run_turn(
                v03_clarify_event,
                make_request("ORIGINAL-V03-CLARIFY"),
                CountingModel(),
                "real-v03-clarify",
                [],
            )
            v03_conflict_event = _make_event(CORE_V03_CONFLICT_QUERY)
            v03_model = CountingModel()
            await _run_turn(
                v03_conflict_event,
                make_request("ORIGINAL-V03-CONFLICT"),
                v03_model,
                "real-v03-conflict",
                [],
            )
            v03_provider.close()
            v03_conflict_text = (
                v03_conflict_event.sent_texts[0]
                if v03_conflict_event.sent_texts
                else ""
            )
            check(
                "real_cyrene_mind_v03_true_conflict_asks_only_clarify",
                v03_clarify_event.sent_texts == [CORE_V03_DISPLAY]
                and v03_calls["count"] == 1
                and v03_model.count() == 0
                and v03_conflict_event.is_stopped()
                and bool(v03_conflict_event.sent_texts)
                and "序号和日期不一致" in v03_conflict_text
                and "第 2 场：5 月 20 日 14:00" in v03_conflict_text
                and "第 3 场：6 月 17 日 10:00" in v03_conflict_text
                and "core:" not in v03_conflict_text
                and v03_pilot.pending_clarifications() == 1,
                {
                    "clarify_direct_texts": v03_clarify_event.sent_texts,
                    "conflict_direct_texts": v03_conflict_event.sent_texts,
                    "provider_calls": v03_calls["count"],
                    "model_calls": v03_model.count(),
                    "pending": v03_pilot.pending_clarifications(),
                },
                layers=real_wheel_layers,
            )

            expired_clock = {"now": 1000.0}
            expired_provider = private_recall.CoreRecallProvider(
                str(core_db), limit=10, now=lambda: real_now
            )
            reset()
            expired_pilot = new_pilot(
                expired_provider, now=lambda: expired_clock["now"]
            )
            plugin.private_pilot = expired_pilot
            expired_event = _make_event(CORE_CLARIFY_QUERY)
            await _run_turn(
                expired_event,
                make_request("ORIGINAL-EXPIRED-CLARIFY"),
                CountingModel(),
                "real-expired-clarify",
                [],
            )
            expired_clock["now"] += private_recall.CLARIFY_TTL_SECONDS + 1
            expired_event2 = _make_event("第二场")
            expired_model = CountingModel()
            await _run_turn(
                expired_event2,
                make_request("ORIGINAL-EXPIRED-SECOND"),
                expired_model,
                "real-expired-second",
                [],
            )
            expired_provider.close()
            check(
                "real_cyrene_mind_expired_selection_asks_to_restate",
                expired_event2.sent_texts == [CLARIFY_REASK_TEXT]
                and expired_model.count() == 0
                and expired_pilot.pending_clarifications() == 0
                and CORE_DROPPED_REF not in expired_event2.sent_texts[0]
                and CORE_DROPPED_TEXT not in expired_event2.sent_texts[0],
                {
                    "direct_texts": expired_event2.sent_texts,
                    "model_calls": expired_model.count(),
                    "pending": expired_pilot.pending_clarifications(),
                },
                layers=real_wheel_layers,
            )

            other_provider = private_recall.CoreRecallProvider(
                str(core_db), limit=10, now=lambda: real_now
            )
            reset()
            other_pilot = new_pilot(other_provider)
            plugin.private_pilot = other_pilot
            other_event = _make_event(CORE_CLARIFY_QUERY)
            await _run_turn(
                other_event,
                make_request("ORIGINAL-OTHER-CLARIFY"),
                CountingModel(),
                "real-other-clarify",
                [],
            )
            other_pilot.subject_map = {
                NAMESPACE: {ACTOR: "host-gate-other-subject"}
            }
            other_event2 = _make_event("第二场")
            other_model = CountingModel()
            await _run_turn(
                other_event2,
                make_request("ORIGINAL-OTHER-SECOND"),
                other_model,
                "real-other-second",
                [],
            )
            other_provider.close()
            check(
                "real_cyrene_mind_other_subject_selection_asks_to_restate",
                other_event2.sent_texts == [CLARIFY_REASK_TEXT]
                and other_model.count() == 0
                and CORE_DROPPED_REF not in other_event2.sent_texts[0]
                and CORE_DROPPED_TEXT not in other_event2.sent_texts[0],
                {
                    "direct_texts": other_event2.sent_texts,
                    "model_calls": other_model.count(),
                },
                layers=real_wheel_layers,
            )

            conflict_provider = private_recall.CoreRecallProvider(
                str(core_db), limit=10, now=lambda: real_now
            )
            conflict_calls = {"count": 0}

            async def conflict_provider_call(request):
                conflict_calls["count"] += 1
                return conflict_provider(request)

            reset()
            conflict_pilot = new_pilot(conflict_provider_call)
            plugin.private_pilot = conflict_pilot
            await _run_turn(
                _make_event(CORE_CLARIFY_QUERY),
                make_request("ORIGINAL-CONFLICT-CLARIFY"),
                CountingModel(),
                "real-conflict-clarify",
                [],
            )
            conflict_event = _make_event(CORE_CONFLICT_QUERY)
            conflict_model = CountingModel()
            await _run_turn(
                conflict_event,
                make_request("ORIGINAL-CONFLICT-SECOND"),
                conflict_model,
                "real-conflict-second",
                [],
            )
            conflict_provider.close()
            check(
                "real_cyrene_mind_ordinal_date_conflict_requests_clarification",
                conflict_calls["count"] == 1
                and conflict_model.count() == 0
                and conflict_event.is_stopped()
                and bool(conflict_event.sent_texts)
                and "序号和日期不一致" in conflict_event.sent_texts[0]
                and CORE_DROPPED_TEXT not in conflict_event.sent_texts[0]
                and conflict_pilot.pending_clarifications() == 1,
                {
                    "provider_calls": conflict_calls["count"],
                    "model_calls": conflict_model.count(),
                    "direct_texts": conflict_event.sent_texts,
                    "pending": conflict_pilot.pending_clarifications(),
                },
                layers=real_wheel_layers,
            )

            range_provider = private_recall.CoreRecallProvider(
                str(core_db), limit=10, now=lambda: real_now
            )
            range_calls = {"count": 0}

            async def range_provider_call(request):
                range_calls["count"] += 1
                return range_provider(request)

            reset()
            range_pilot = new_pilot(range_provider_call)
            plugin.private_pilot = range_pilot
            await _run_turn(
                _make_event(CORE_CLARIFY_QUERY),
                make_request("ORIGINAL-RANGE-CLARIFY"),
                CountingModel(),
                "real-range-clarify",
                [],
            )
            range_event = _make_event("第三场")
            range_model = CountingModel()
            await _run_turn(
                range_event,
                make_request("ORIGINAL-RANGE-SECOND"),
                range_model,
                "real-range-second",
                [],
            )
            range_provider.close()
            check(
                "real_cyrene_mind_out_of_range_ordinal_requests_clarification",
                range_calls["count"] == 1
                and range_model.count() == 0
                and range_event.is_stopped()
                and bool(range_event.sent_texts)
                and "只找到 2 场" in range_event.sent_texts[0]
                and range_pilot.pending_clarifications() == 1,
                {
                    "provider_calls": range_calls["count"],
                    "model_calls": range_model.count(),
                    "direct_texts": range_event.sent_texts,
                    "pending": range_pilot.pending_clarifications(),
                },
                layers=real_wheel_layers,
            )

            real_blank = private_recall.CoreRecallProvider(
                str(core_db), limit=10, now=lambda: real_now
            )
            reset()
            plugin.private_pilot = new_pilot(real_blank)
            event = _make_event("zzzz-no-such-memory")
            request = make_request("ORIGINAL-REAL-WHEEL-BLANK")
            model = CountingModel()
            await _run_turn(event, request, model, "real-wheel-blank", [])
            expected_blank = private_recall.DEFAULT_BLANK_TEXT
            real_blank.close()
            check(
                "real_cyrene_mind_no_hit_blank_is_direct_with_zero_model_calls",
                model.count() == 0
                and event.is_stopped()
                and event.sent_texts == [expected_blank]
                and request.prompt == "ORIGINAL-REAL-WHEEL-BLANK"
                and plugin._pilot_direct == {}
                and legacy_calls["count"] == 0,
                {
                    "model_calls": model.count(),
                    "stopped": event.is_stopped(),
                    "direct_texts": event.sent_texts,
                    "expected_blank": expected_blank,
                    "req_prompt": request.prompt,
                    "legacy_calls": legacy_calls["count"],
                },
                layers=real_wheel_layers,
            )
        except Exception as exc:  # noqa: BLE001 - 单步失败不丢已有检查
            import traceback

            check(
                "real_cyrene_mind_wheel_entrypoints_executed",
                False,
                {
                    "error_type": type(exc).__name__,
                    "traceback_tail": traceback.format_exc()[-3000:],
                    "installed_target": str(wheel_target),
                },
                layers=real_wheel_layers,
            )
        finally:
            if runtime is not None:
                try:
                    runtime.close()
                except Exception:
                    pass
            for stale in [
                name
                for name in sys.modules
                if name == "cyrene_mind" or name.startswith("cyrene_mind.")
            ]:
                del sys.modules[stale]
            if target_str in sys.path:
                sys.path.remove(target_str)
    else:
        check(
            "real_cyrene_mind_wheel_available_for_worker",
            False,
            {
                "reason": "wheel not installed into an importable target",
                "core_wheel_target": str(core_wheel_target) if core_wheel_target else None,
            },
            layers=[LAYERS_REAL_HOST, LAYERS_REAL_WHEEL],
        )

    core_provider, core_seen = _build_synthetic_core_provider(module)

    # -- 7. answer 只传选中证据，引用可回查 --------------------------------
    reset()
    plugin.private_pilot = new_pilot(core_provider)
    event = _make_event("answer-question")
    request = make_request()
    model = CountingModel()
    outcome = await _run_turn(event, request, model, "answer", [])
    final_text = outcome["response_text"] or ""
    citation_hits = re.findall(r"\[(core:[^\]]+)\]", final_text)
    citations_resolvable = all(
        ref in CORE_CITATIONS
        and CORE_CITATIONS[ref] in final_text
        for ref in citation_hits
    )
    check(
        "answer_passes_only_selected_evidence_and_resolvable_citations",
        model.count() == 1
        and SELECTED_TEXT in (request.prompt or "")
        and SELECTED_TEXT in final_text
        and SELECTED_REF in final_text
        and SELECTED_ID in final_text
        and UNSELECTED_TEXT not in (request.prompt or "")
        and UNSELECTED_TEXT not in final_text
        and citation_hits
        and citations_resolvable
        and plugin._pilot_direct == {}
        and legacy_calls["count"] == 0,
        {
            "model_calls": model.count(),
            "direct_texts": event.sent_texts,
            "citations": citation_hits,
            "citation_registry": sorted(CORE_CITATIONS),
            "selected_in_prompt": SELECTED_TEXT in (request.prompt or ""),
            "unselected_in_prompt": UNSELECTED_TEXT in (request.prompt or ""),
            "unselected_in_response": UNSELECTED_TEXT in final_text,
            "legacy_calls": legacy_calls["count"],
            "recall_calls": core_seen.get("recall_calls"),
        },
    )

    # -- 8. 同会话两轮重叠、完成顺序反转 -----------------------------------
    reset()
    answer_entered = asyncio.Event()
    answer_gate = asyncio.Event()
    concurrent_provider, concurrent_seen = _build_synthetic_core_provider(module)

    async def overlap_provider(request):
        content = request.get("content")
        if content == "concurrent-answer":
            answer_entered.set()
            await answer_gate.wait()
            return concurrent_provider(request)
        if content == "concurrent-clarify":
            return _policy("clarify", clarify=clarify_text)
        raise AssertionError(f"unexpected content: {content!r}")

    plugin.private_pilot = new_pilot(overlap_provider)
    answer_event = _make_event("concurrent-answer")
    clarify_event = _make_event("concurrent-clarify")
    answer_request = make_request("ORIGINAL-CONCURRENT-ANSWER")
    clarify_request = make_request("ORIGINAL-CONCURRENT-CLARIFY")
    model = CountingModel()
    completion_order: list[str] = []

    answer_task = asyncio.create_task(
        _run_turn(
            answer_event,
            answer_request,
            model,
            "answer",
            completion_order,
        )
    )
    timed_out = False
    try:
        await asyncio.wait_for(answer_entered.wait(), timeout=5)
        clarify_outcome = await _run_turn(
            clarify_event,
            clarify_request,
            model,
            "clarify",
            completion_order,
        )
        answer_gate.set()
        answer_outcome = await asyncio.wait_for(answer_task, timeout=10)
    except asyncio.TimeoutError:
        timed_out = True
        answer_gate.set()
        if not answer_task.done():
            answer_task.cancel()
        clarify_outcome = {}
        answer_outcome = {}
    final_answer_text = (answer_outcome.get("response_text") or "")
    answer_citations = re.findall(r"\[(core:[^\]]+)\]", final_answer_text)
    check(
        "same_session_overlap_reversed_completion_keeps_attribution",
        not timed_out
        and completion_order == ["clarify", "answer"]
        and model.count("clarify") == 0
        and model.count("answer") == 1
        and clarify_event.sent_texts == [clarify_text]
        and clarify_request.prompt == "ORIGINAL-CONCURRENT-CLARIFY"
        and answer_event.sent_texts == []
        and SELECTED_TEXT in (answer_request.prompt or "")
        and SELECTED_TEXT in final_answer_text
        and SELECTED_REF in final_answer_text
        and clarify_text not in final_answer_text
        and answer_citations
        and all(ref in CORE_CITATIONS for ref in answer_citations)
        and plugin._pilot_direct == {},
        {
            "completion_order": completion_order,
            "model_calls_total": model.count(),
            "model_calls_answer": model.count("answer"),
            "model_calls_clarify": model.count("clarify"),
            "clarify_direct_texts": clarify_event.sent_texts,
            "clarify_req_prompt": clarify_request.prompt,
            "answer_direct_texts": answer_event.sent_texts,
            "answer_citations": answer_citations,
            "answer_has_selected": SELECTED_TEXT in final_answer_text,
            "answer_has_clarify_text": clarify_text in final_answer_text,
            "pilot_direct": dict(plugin._pilot_direct),
            "timed_out": timed_out,
        },
    )

    # -- 9. 旧轮失败后下一轮恢复 -------------------------------------------
    reset()
    failing_pilot.provider = core_provider
    plugin.private_pilot = failing_pilot
    event = _make_event("recovery-answer-question")
    request = make_request()
    model = CountingModel()
    outcome = await _run_turn(event, request, model, "recovery-answer", [])
    final_text = outcome["response_text"] or ""
    check(
        "recovery_after_previous_failure_answer_path_works",
        model.count() == 1
        and SELECTED_TEXT in final_text
        and SELECTED_REF in final_text
        and plugin._pilot_direct == {}
        and legacy_calls["count"] == 0
        and failing_pilot.failures.get("RuntimeError") == 1,
        {
            "model_calls": model.count(),
            "citations": re.findall(r"\[(core:[^\]]+)\]", final_text),
            "failures_still": failing_pilot.failures,
            "legacy_calls": legacy_calls["count"],
        },
    )

    reset()
    failing_pilot.provider = lambda _r: _policy("clarify", clarify=clarify_text)
    event = _make_event("recovery-clarify-question")
    request = make_request("ORIGINAL-RECOVERY-CLARIFY")
    model = CountingModel()
    await _run_turn(event, request, model, "recovery-clarify", [])
    check(
        "recovery_after_previous_failure_clarify_still_direct",
        model.count() == 0
        and event.is_stopped()
        and event.sent_texts == [clarify_text]
        and request.prompt == "ORIGINAL-RECOVERY-CLARIFY"
        and plugin._pilot_direct == {},
        {
            "model_calls": model.count(),
            "direct_texts": event.sent_texts,
            "req_prompt": request.prompt,
        },
    )

    try:
        maybe_awaitable = plugin.terminate()
        if inspect.isawaitable(maybe_awaitable):
            await maybe_awaitable
    except Exception:
        pass

    return _assemble(
        checks,
        layers_by_check,
        tmp,
        plugin_sha,
        astrbot_version,
        astrbot_path,
        plugin_module=module_path,
        binding=binding,
    )


def _assemble(
    checks: list[dict[str, Any]],
    layers_by_check: dict[str, list[str]],
    tmp: Path,
    plugin_sha: str | None,
    astrbot_version: str,
    astrbot_path: Path,
    *,
    plugin_module: str | None = None,
    binding: dict[str, Any] | None = None,
) -> dict[str, Any]:
    passed = [item for item in checks if item["ok"]]
    failed = [item for item in checks if not item["ok"]]
    result = {
        "issue": ISSUE_URL,
        "generated_at": _now().isoformat(),
        "result": "pass" if checks and not failed else "fail",
        "all_checks_passed": bool(checks) and not failed,
        "summary": {
            "total": len(checks),
            "passed": len(passed),
            "failed": len(failed),
        },
        "host": {
            "astrbot_version": astrbot_version,
            "expected_astrbot_version": EXPECTED_ASTRBOT,
            "astrbot_module": str(astrbot_path),
            "dispatch": "astrbot.core.pipeline.context_utils.call_event_hook",
            "event_class": "astrbot.core.platform.astr_message_event.AstrMessageEvent",
            "handler_binding": "functools.partial(raw_handler, plugin_instance)",
            "plugin_module": plugin_module,
            "binding": binding or {},
        },
        "fixtures": {
            "synthetic_events": True,
            "synthetic_namespace": NAMESPACE,
            "synthetic_session": SESSION,
            "synthetic_actor": ACTOR,
            "synthetic_subject": SUBJECT,
            "counting_model_provider": True,
            "synthetic_core_policy": True,
            "real_core_wheel": any(
                LAYERS_REAL_WHEEL in layers_by_check.get(item["name"], [])
                for item in checks
            ),
            "temporary_database": str(tmp / "plugin.db"),
        },
        "plugin": {
            "sha": plugin_sha,
            "path": None,
        },
        "checks": checks,
        "evidence_levels": {
            "real_host_executed": [
                item["name"]
                for item in checks
                if LAYERS_REAL_HOST in layers_by_check.get(item["name"], [])
            ],
            "real_wheel_executed": [
                item["name"]
                for item in checks
                if LAYERS_REAL_WHEEL in layers_by_check.get(item["name"], [])
            ],
            "stub_executed": [
                item["name"]
                for item in checks
                if LAYERS_STUB in layers_by_check.get(item["name"], [])
            ],
            "synthetic_event_and_temp_db": [
                item["name"]
                for item in checks
                if LAYERS_SYNTHETIC in layers_by_check.get(item["name"], [])
            ],
            "pending": PENDING,
        },
    }
    return result


def _worker(
    plugin_path: Path,
    plugin_sha: str | None,
    *,
    core_wheel_target: Path | None = None,
    core_wheel_sha256: str | None = None,
) -> dict[str, Any]:
    try:
        return asyncio.run(
            _run_checks(
                plugin_path,
                plugin_sha,
                core_wheel_target=core_wheel_target,
                core_wheel_sha256=core_wheel_sha256,
            )
        )
    except Exception as exc:  # noqa: BLE001 - 验收失败要写机器可读结果
        import traceback

        return {
            "issue": ISSUE_URL,
            "generated_at": _now().isoformat(),
            "result": "fail",
            "all_checks_passed": False,
            "checks": [
                {
                    "name": "worker_completed",
                    "ok": False,
                    "detail": {
                        "error_type": type(exc).__name__,
                        "traceback_tail": traceback.format_exc()[-4000:],
                    },
                    "layers": [LAYERS_REAL_HOST],
                }
            ],
            "summary": {"total": 1, "passed": 0, "failed": 1},
            "evidence_levels": {
                "real_host_executed": [],
                "real_wheel_executed": [],
                "stub_executed": [],
                "synthetic_event_and_temp_db": [],
                "pending": PENDING,
            },
        }


# ---------------------------------------------------------------------------
# 编排入口
# ---------------------------------------------------------------------------


def _orchestrator(args: argparse.Namespace) -> int:
    repo = Path(__file__).resolve().parents[2]
    script_info = _script_identity(repo)
    commands: list[dict] = []
    plugin_meta: types.SimpleNamespace | None = None
    result_path = (
        Path(args.json).expanduser().resolve()
        if args.json
        else Path(tempfile.mkdtemp(prefix="stage3-host-gate-result-"))
        / "stage3_pilot_host_gate_result.json"
    )

    try:
        host_python, host_commands = _ensure_host_python(args, repo)
        commands.extend(host_commands)
        plugin_path, plugin_sha, plugin_commands, plugin_meta = _prepare_plugin(
            args, repo
        )
        commands.extend(plugin_commands)

        expected_sha = None
        if args.expect_sha:
            expected_sha = _resolve_commit(repo, args.expect_sha)

        wheel_path = _resolve_core_wheel(args)
        wheel_expected = (args.core_wheel_sha256 or CORE_WHEEL_SHA256).lower()
        wheel_sha: str | None = None
        wheel_target: Path | None = None
        wheel_install: dict[str, Any] | None = None
        wheel_checks: list[dict[str, Any]] = []
        if wheel_path is None:
            wheel_checks.append(
                {
                    "name": "core_wheel_artifact_provided",
                    "ok": False,
                    "detail": {"reason": "pass --wheel or set CYRENE_CORE_WHEEL"},
                    "layers": [],
                }
            )
        else:
            wheel_sha = _sha256_file(wheel_path)
            sha_ok = wheel_sha == wheel_expected
            wheel_checks.append(
                {
                    "name": "core_wheel_sha256_matches_expected",
                    "ok": sha_ok,
                    "detail": {
                        "path": str(wheel_path),
                        "actual": wheel_sha,
                        "expected": wheel_expected,
                    },
                    "layers": [],
                }
            )
            if sha_ok:
                target = Path(tempfile.mkdtemp(prefix="stage3-core-target-"))
                wheel_install = _install_core_wheel(
                    host_python, wheel_path, target, wheel_expected
                )
                commands.append(wheel_install["run"])
                wheel_target = target
                wheel_checks.append(
                    {
                        "name": "core_wheel_installed_for_worker",
                        "ok": bool(wheel_install["installed"])
                        and wheel_install["run"]["exit_code"] == 0,
                        "detail": {
                            "target": str(target),
                            "exit_code": wheel_install["run"]["exit_code"],
                            "installed": wheel_install["installed"],
                            "stderr_tail": wheel_install["run"]["stderr_tail"][-1000:],
                        },
                        "layers": [],
                    }
                )
            else:
                wheel_checks.append(
                    {
                        "name": "core_wheel_installed_for_worker",
                        "ok": False,
                        "detail": {"reason": "sha256 mismatch; not installed"},
                        "layers": [],
                    }
                )

        worker_result = result_path.with_name(result_path.stem + "_worker.json")
        worker_cmd = [
            str(host_python),
            str(Path(__file__).resolve()),
            "--worker",
            "--plugin-path",
            str(plugin_path),
            "--plugin-sha",
            plugin_sha or "",
            "--result",
            str(worker_result),
        ]
        if wheel_target is not None:
            worker_cmd.extend(
                [
                    "--core-wheel-target",
                    str(wheel_target),
                    "--core-wheel-sha256",
                    wheel_expected,
                ]
            )
        worker_run = _run_command(worker_cmd, cwd=plugin_path)
        commands.append(worker_run)

        if worker_result.is_file():
            payload = json.loads(worker_result.read_text(encoding="utf-8"))
        else:
            payload = {
                "issue": ISSUE_URL,
                "result": "fail",
                "all_checks_passed": False,
                "checks": [
                    {
                        "name": "worker_wrote_result",
                        "ok": False,
                        "detail": {
                            "worker_exit_code": worker_run["exit_code"],
                            "stderr_tail": worker_run["stderr_tail"],
                        },
                        "layers": [LAYERS_REAL_HOST],
                    }
                ],
                "evidence_levels": {
                    "real_host_executed": [],
                    "real_wheel_executed": [],
                    "stub_executed": [],
                    "synthetic_event_and_temp_db": [],
                    "pending": PENDING,
                },
            }

        checks = payload.setdefault("checks", [])
        if args.expect_script_sha:
            checks.insert(
                0,
                {
                    "name": "acceptance_script_sha_matches_expected",
                    "ok": script_info["blob_sha"] == args.expect_script_sha,
                    "detail": {
                        "actual": script_info["blob_sha"],
                        "expected": args.expect_script_sha,
                        "commit": script_info["commit"],
                    },
                    "layers": [],
                },
            )
        insert_at = 1 if args.expect_script_sha else 0
        checks[insert_at:insert_at] = wheel_checks
        if expected_sha:
            actual = (plugin_sha or "").strip()
            checks.append(
                {
                    "name": "plugin_sha_matches_expected",
                    "ok": actual == expected_sha,
                    "detail": {"actual": actual, "expected": expected_sha},
                    "layers": [],
                }
            )
        failed = [item for item in checks if not item["ok"]]
        payload["result"] = "pass" if checks and not failed else "fail"
        payload["all_checks_passed"] = bool(checks) and not failed
        payload["summary"] = {
            "total": len(checks),
            "passed": sum(1 for item in checks if item["ok"]),
            "failed": len(failed),
        }
        payload["plugin"] = {
            "requested": args.plugin_sha or args.plugin_ref or args.plugin_path,
            "path": str(plugin_path),
            "sha": plugin_sha,
            "expected_sha": expected_sha,
            "head": (plugin_sha or "")[:12],
        }
        payload["script"] = {
            **script_info,
            "expected_blob_sha": args.expect_script_sha,
        }
        payload["environment"] = {
            "python": sys.version,
            "host_python": str(host_python),
            "host_astrbot": _astrbot_version(host_python),
            "baseline": BASELINE_REF,
            "cwd": os.getcwd(),
            "core_wheel_sha256": wheel_expected,
        }
        payload["core_wheel"] = {
            "provided": wheel_path is not None,
            "path": str(wheel_path) if wheel_path is not None else None,
            "actual_sha256": wheel_sha,
            "expected_sha256": wheel_expected,
            "installed_target": str(wheel_target) if wheel_target is not None else None,
            "installed": bool(wheel_install and wheel_install["installed"]),
            "boundary": (
                "installed into a temp --target only; host site-packages untouched"
            ),
        }
        payload["commands"] = [
            {
                "argv": item["argv"],
                "exit_code": item["exit_code"],
                "stdout_tail": item.get("stdout_tail", "")[-1000:],
                "stderr_tail": item.get("stderr_tail", "")[-1000:],
            }
            for item in commands
        ]
        rerun_parts = [
            f"python {Path(__file__).relative_to(repo)}",
            f"--plugin-sha {plugin_sha or '<sha>'}",
            f"--expect-sha {expected_sha or plugin_sha or '<sha>'}",
            f"--expect-script-sha {script_info['blob_sha'] or '<sha>'}",
        ]
        if wheel_path is not None:
            rerun_parts.append(f"--wheel {wheel_path}")
        rerun_parts.append(f"--json {result_path}")
        payload["rerun"] = " ".join(rerun_parts)
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        print(f"result: {payload['result']}")
        print(
            "checks: "
            f"{payload['summary']['passed']}/{payload['summary']['total']} passed"
        )
        print(f"plugin: {plugin_sha}")
        print(
            f"script: {script_info['blob_sha']} @ {(script_info['commit'] or '')[:12]}"
        )
        print(f"astrbot: {payload['environment']['host_astrbot']}")
        print(
            "wheel: "
            f"{wheel_sha or '-'} "
            f"({'installed' if payload['core_wheel']['installed'] else 'not installed'})"
        )
        print(f"json: {result_path}")
        for item in checks:
            mark = "PASS" if item["ok"] else "FAIL"
            print(f"  [{mark}] {item['name']}")
        return 0 if payload["all_checks_passed"] else 1
    finally:
        if plugin_meta is not None and not args.keep_worktree:
            _cleanup_worktree(repo, plugin_meta)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Stage 3 授权私聊回忆的独立 AstrBot 4.30.3 宿主门禁"
    )
    parser.add_argument("--plugin-path", default=None, help="待测插件目录")
    parser.add_argument("--plugin-sha", default=None, help="待测插件固定 SHA")
    parser.add_argument("--plugin-ref", default=None, help="待测插件分支或标签")
    parser.add_argument("--expect-sha", default=None, help="期望的待测插件 SHA")
    parser.add_argument(
        "--expect-script-sha", default=None, help="期望的验收脚本 git blob SHA"
    )
    parser.add_argument(
        "--wheel",
        default=None,
        help="真实 Cyrene-Mind wheel 路径（或设 CYRENE_CORE_WHEEL）",
    )
    parser.add_argument(
        "--core-wheel-sha256",
        default=None,
        help="期望的 wheel SHA-256（默认钉住归档构件）",
    )
    parser.add_argument("--host-python", default=None, help="已装 astrbot 4.30.3 的解释器")
    parser.add_argument("--venv", default=None, help="隔离 venv 路径（复用或创建）")
    parser.add_argument("--json", default=None, help="机器可读结果输出路径")
    parser.add_argument("--keep-worktree", action="store_true", help="保留临时 worktree")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--result", default=None, help=argparse.SUPPRESS)
    parser.add_argument(
        "--core-wheel-target", default=None, help=argparse.SUPPRESS
    )
    args = parser.parse_args(argv)

    if args.worker:
        if not args.plugin_path or not args.result:
            parser.error("--worker requires --plugin-path and --result")
        payload = _worker(
            Path(args.plugin_path).expanduser().resolve(),
            args.plugin_sha or None,
            core_wheel_target=(
                Path(args.core_wheel_target).expanduser().resolve()
                if args.core_wheel_target
                else None
            ),
            core_wheel_sha256=args.core_wheel_sha256,
        )
        out = Path(args.result).expanduser().resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return 0 if payload.get("all_checks_passed") else 1

    return _orchestrator(args)


if __name__ == "__main__":
    raise SystemExit(main())
