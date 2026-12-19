"""Stage 3 pilot 的真实 Core provider 隔离验收（固定 wheel）。

编排进程在临时 venv 里只安装固定 wheel（``--no-deps``），再用该解释器运行
worker。worker 用合成查询与临时 Core 库验证：

* 真实 ``service.recall`` 的选定证据、引用与部分支持进入回复；
* 无命中时采用留白渲染；
* 未授权 / 默认关闭 / 构件摘要不符 / 库不可用时回退原链路；
* 召回不新增任何 Core 写入。

只使用合成夹具，不提交真实日志、账号、配置或数据库。
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import types
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO_ROOT))

import stage3_acceptance as base  # noqa: E402

ISSUE_URL = "https://github.com/Lichfa0405/cyrene-memory/issues/4"
DEFAULT_JSON = HERE / "stage3_private_recall_core_result.json"
WHEEL_NAME = "cyrene_mind-0.1.0-py3-none-any.whl"
EXPECTED_WHEEL_SHA256 = (
    "29076c0a635aac0d158bfa48ec147fc666cfc1cd02dc9135c1fad3e19dd38253"
)
NAMESPACE = "synthetic-instance"
ACTOR = "synthetic-actor"
SUBJECT = "synthetic-subject"
AUTHORIZED = {NAMESPACE: {ACTOR: SUBJECT}}
SELECTED = "10月29日（周四）16:00 开班会，地点教西二楼"
DROPPED = "11月5日（周四）16:00 开班会，地点教西二楼"


def run(coro):
    return asyncio.run(coro)


def git_head() -> str:
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT),
        text=True, capture_output=True, check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else "unknown"


def table_counts(db_path: Path) -> dict[str, int]:
    tables = (
        "memories", "source_refs", "events", "event_source_refs",
        "profile_snapshots", "schema_version",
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


def make_event(**overrides):
    kwargs = {
        "sender_id": ACTOR,
        "sender_name": "Synthetic",
        "session_id": "synthetic-session",
        "platform_id": NAMESPACE,
        "message_type": "FriendMessage",
    }
    kwargs.update(overrides)
    event = base.FakeEvent(**kwargs)
    event.message_str = "synthetic query"
    return event


def make_config(db_path: Path, *, enabled: bool, **overrides):
    config = {
        "livingmemory_compat": {"enabled": False},
        "memory_injection": {"enabled": True, "max_chars": 800},
        "embedding": {"enabled": False},
        "reflection": {"enabled": False},
        "core_shadow_enable": False,
        "core_recall_pilot_enable": enabled,
        "core_shadow_db": str(db_path),
        "core_shadow_subject_map": json.dumps(AUTHORIZED),
        "core_shadow_limit": 5,
    }
    config.update(overrides)
    return config


def worker(wheel: Path) -> dict:
    import cyrene_mind
    from cyrene_mind.runtime import build_runtime, legacy_pipeline
    from cyrene_mind.domain.models import (
        EventEnvelope, MemoryKind, MemoryRecord, SourceRef,
    )

    base.install_astrbot_stubs()
    tmp = Path(tempfile.mkdtemp(prefix="stage3-core-pilot-"))
    os.environ["CYRENE_DB"] = str(tmp / "plugin.db")
    plugin_mod = base.load_plugin_module()

    checks: list[dict] = []

    def check(name, ok, detail=None):
        checks.append({"name": name, "ok": bool(ok), "detail": detail or {}})

    wheel_sha = base.sha256_file(wheel)
    check(
        "wheel_sha256_matches_fixed_artifact",
        wheel_sha == EXPECTED_WHEEL_SHA256,
        {"wheel_sha256": wheel_sha, "expected": EXPECTED_WHEEL_SHA256},
    )
    module_path = getattr(cyrene_mind, "__file__", "") or ""
    check(
        "core_imported_from_isolated_site_packages",
        "site-packages" in module_path
        and not module_path.startswith(str(REPO_ROOT)),
        {"module_path": module_path},
    )

    db_path = tmp / "core.db"
    runtime = build_runtime(db_path, legacy_pipeline())
    now = datetime(2026, 12, 8, tzinfo=UTC)

    def seed(record_id, content, refs, event_time):
        memory = MemoryRecord(
            record_id=record_id,
            subject_id=SUBJECT,
            kind=MemoryKind.EPISODIC,
            content=content,
            created_at=now,
            source_refs=refs,
            metadata={"event_time": event_time},
        )
        event = EventEnvelope(
            event_id=f"event-{record_id}",
            subject_id=SUBJECT,
            event_type="message",
            occurred_at=now,
            recorded_at=now,
            source_refs=refs,
            payload={"content": content},
        )
        runtime.service.record(
            memory=memory, event=event, idempotency_key=f"key-{record_id}"
        )

    ref = (SourceRef(source_system="core", source_id="msg-selected"),)
    seed("mem-selected", SELECTED, ref, "2026-10-29T16:00:00+08:00")
    seed("mem-dropped", DROPPED, (), "2026-11-05T16:00:00+08:00")
    counts_seeded = table_counts(db_path)
    check(
        "synthetic_core_seed_written",
        counts_seeded.get("memories") == 2 and counts_seeded.get("events") == 2,
        counts_seeded,
    )
    runtime.close()

    def make_plugin(config):
        return plugin_mod.CyreneMemoryPlugin(types.SimpleNamespace(), config)

    def legacy_block(plugin):
        async def legacy(user_id, query="", event=None):
            return "LEGACY-BLOCK"

        plugin._build_memory_block = legacy
        return plugin

    # 1) 真实 Core：选定证据 + 部分支持 + 可回查引用进入回复
    plugin = make_plugin(make_config(db_path, enabled=True))
    async def must_not_build(*_a, **_kw):
        raise AssertionError("real Core evidence must replace legacy block")

    plugin._build_memory_block = must_not_build
    before = table_counts(db_path)
    event = make_event()
    event.message_str = "10月29日班会几点开始、带队老师是谁"
    req = types.SimpleNamespace(prompt="ORIGINAL")
    run(plugin.on_llm_request(event, req))
    after = table_counts(db_path)
    check(
        "real_core_selected_evidence_enters_reply",
        SELECTED in req.prompt
        and "[core:msg-selected]" in req.prompt
        and "部分支持" in req.prompt
        and "人员" in req.prompt
        and DROPPED not in req.prompt
        and event.stopped is False,
        {"prompt": req.prompt},
    )
    check(
        "real_core_recall_makes_no_writes",
        before == after,
        {"before": before, "after": after},
    )
    run(plugin.terminate())

    # 2) 选中命中缺引用：降级留白，请求前直发并跳过模型
    plugin = make_plugin(make_config(db_path, enabled=True))
    plugin._build_memory_block = must_not_build
    event = make_event()
    event.message_str = "11月5日班会几点开始"
    req = types.SimpleNamespace(prompt="ORIGINAL")
    run(plugin.on_llm_request(event, req))
    check(
        "real_core_blank_direct_send_skips_model",
        event.stopped is True
        and event.sent == [plugin_mod.private_recall.DEFAULT_BLANK_TEXT]
        and req.prompt == "ORIGINAL",
        {"stopped": event.stopped, "sent": event.sent, "prompt": req.prompt},
    )
    run(plugin.terminate())

    # 3) 默认关闭：不构建真实 provider，走老链路
    plugin = legacy_block(make_plugin(make_config(db_path, enabled=False)))
    check(
        "default_off_uses_legacy_path",
        plugin.private_pilot is not None
        and plugin.private_pilot.enabled is False
        and plugin.private_pilot.provider is None,
        {"enabled": getattr(plugin.private_pilot, "enabled", None)},
    )
    req = types.SimpleNamespace(prompt="ORIGINAL")
    run(plugin.on_llm_request(make_event(), req))
    check(
        "default_off_keeps_original_reply",
        req.prompt == "LEGACY-BLOCK\n\nORIGINAL",
        {"prompt": req.prompt},
    )
    run(plugin.terminate())

    # 4) 未授权：群聊不进入 Core
    plugin = legacy_block(make_plugin(make_config(db_path, enabled=True)))
    req = types.SimpleNamespace(prompt="ORIGINAL")
    run(plugin.on_llm_request(make_event(message_type="GroupMessage"), req))
    check(
        "unauthorized_group_uses_legacy_path",
        req.prompt == "ORIGINAL",
        {"prompt": req.prompt},
    )
    run(plugin.terminate())

    # 5) 构件/库不可用：回退老链路并记录固定失败类型
    missing_db = tmp / "missing-core.db"
    plugin = legacy_block(make_plugin(make_config(missing_db, enabled=True)))
    req = types.SimpleNamespace(prompt="ORIGINAL")
    run(plugin.on_llm_request(make_event(), req))
    check(
        "missing_core_db_falls_back",
        req.prompt == "LEGACY-BLOCK\n\nORIGINAL"
        and plugin.private_pilot.failures.get("FileNotFoundError") == 1,
        {"prompt": req.prompt, "failures": plugin.private_pilot.failures},
    )
    run(plugin.terminate())

    # 6) wheel 摘要不符：来源校验在构造 Runtime 前拒绝
    real_dist = importlib.metadata.distribution
    real = real_dist("cyrene-mind")

    class FakeDist:
        version = real.version

        def locate_file(self, part):
            return real.locate_file(part)

        def read_text(self, _name):
            return '{"archive_info":{"hashes":{"sha256":"deadbeef"}}}'

    importlib.metadata.distribution = (
        lambda name=None: FakeDist() if name == "cyrene-mind" else real_dist(name)
    )
    try:
        pilot = plugin_mod.private_recall.PrivateRecallPilot(
            enabled=True,
            subject_map=AUTHORIZED,
            provider=plugin_mod.private_recall.CoreRecallProvider(
                str(db_path), limit=5
            ),
        )
        plan = run(pilot.plan({
            "session_id": "synthetic-session",
            "sender_id": ACTOR,
            "sender_name": "Synthetic",
            "content": "周三 整理 任务",
            "timestamp": 1700000000,
            "message_type": "FriendMessage",
            "host_namespace": NAMESPACE,
        }))
    finally:
        importlib.metadata.distribution = real_dist
    check(
        "artifact_mismatch_falls_back",
        plan is None and pilot.failures.get("core_artifact_mismatch") == 1,
        {"failures": pilot.failures},
    )
    pilot.close()

    shutil.rmtree(tmp, ignore_errors=True)
    return {
        "artifacts": {
            "wheel": wheel.name,
            "wheel_sha256": wheel_sha,
            "expected_wheel_sha256": EXPECTED_WHEEL_SHA256,
            "module_path": module_path,
            "module_version": getattr(cyrene_mind, "__version__", None),
        },
        "checks": checks,
    }


def resolve_wheel(explicit: str | None) -> Path:
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if path.is_file():
            return path
        raise SystemExit(f"wheel not found: {path}")
    for ref in ("origin/artifacts/core-wheel-2375b6c1", "s3/artifacts-core-wheel"):
        target = Path(tempfile.mkdtemp(prefix="stage3-core-wheel-")) / WHEEL_NAME
        proc = subprocess.run(
            ["git", "show", f"{ref}:{WHEEL_NAME}"],
            cwd=str(REPO_ROOT), capture_output=True, check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            target.write_bytes(proc.stdout)
            return target
    raise SystemExit("wheel not provided and artifact branch is unavailable")


def orchestrator(args: argparse.Namespace) -> int:
    wheel = resolve_wheel(args.wheel)
    workdir = Path(tempfile.mkdtemp(prefix="stage3-core-pilot-run-"))
    venv_dir = workdir / "venv"
    commands = [base.run_command([sys.executable, "-m", "venv", str(venv_dir)])]
    venv_python = venv_dir / "bin" / "python"
    if not venv_python.is_file():
        venv_python = venv_dir / "Scripts" / "python.exe"
    commands.append(base.run_command([
        str(venv_python), "-m", "pip", "install", "--no-deps",
        "--disable-pip-version-check", str(wheel),
    ]))
    worker_result = workdir / "worker.json"
    commands.append(base.run_command([
        str(venv_python), str(Path(__file__).resolve()),
        "--worker", "--wheel", str(wheel), "--result", str(worker_result),
    ], cwd=REPO_ROOT))

    payload = {
        "issue": ISSUE_URL,
        "generated_at": datetime.now(UTC).isoformat(),
        "python": sys.version,
        "synthetic_fixtures": True,
        "core_wheel_exercised": True,
        "core_wheel_sha256": base.sha256_file(wheel),
        "plugin_commit": git_head(),
        "commands": commands,
        "rerun": (
            "python tests/acceptance/stage3_private_recall_core.py "
            "--json tests/acceptance/stage3_private_recall_core_result.json"
        ),
        "rollback": [
            "core_recall_pilot_enable=false（立即恢复原回复链路）",
            f"git revert {git_head()}（回退真实 provider 接线）",
        ],
    }
    if worker_result.is_file():
        payload.update(json.loads(worker_result.read_text(encoding="utf-8")))
    else:
        payload["checks"] = [{
            "name": "worker_started", "ok": False,
            "detail": {"stderr": commands[-1]["stderr_tail"]},
        }]
    checks = payload.get("checks", [])
    payload["result"] = "pass" if checks and all(c["ok"] for c in checks) else "fail"
    payload["all_checks_passed"] = payload["result"] == "pass"
    out = Path(args.json).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    print(f"result: {payload['result']}")
    print(f"checks: {sum(1 for c in checks if c['ok'])}/{len(checks)} passed")
    print(f"json: {out}")
    for item in checks:
        print(f"  [{'PASS' if item['ok'] else 'FAIL'}] {item['name']}")
    shutil.rmtree(workdir, ignore_errors=True)
    return 0 if payload["all_checks_passed"] else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--wheel", default=None)
    parser.add_argument("--json", default=str(DEFAULT_JSON))
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--result", default=None)
    args = parser.parse_args(argv)
    if args.worker:
        if not args.wheel or not args.result:
            parser.error("--worker requires --wheel and --result")
        Path(args.result).write_text(
            json.dumps(worker(Path(args.wheel)), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return 0
    return orchestrator(args)


if __name__ == "__main__":
    raise SystemExit(main())
