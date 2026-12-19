"""Stage 3 授权私聊 Core 回忆回复接线的隔离验收（合成夹具）。

只加载真实插件 ``main.py`` 与合成策略对象，不访问 Core 私有仓库、真实库、
真实日志、账号或配置。固定插件提交与 Core wheel 哈希，输出机器可读 JSON。

用法::

    python tests/acceptance/stage3_private_recall_pilot.py \
        --json tests/acceptance/stage3_private_recall_pilot_result.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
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
DEFAULT_JSON = HERE / "stage3_private_recall_pilot_result.json"
NAMESPACE = "synthetic-instance"
ACTOR = "synthetic-actor"
SUBJECT = "synthetic-subject"
AUTHORIZED = {NAMESPACE: {ACTOR: SUBJECT}}


def run(coro):
    return asyncio.run(coro)


def git_head() -> str:
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(REPO_ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else "unknown"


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


def make_config(**overrides):
    config = {
        "livingmemory_compat": {"enabled": False},
        "memory_injection": {"enabled": True, "max_chars": 800},
        "embedding": {"enabled": False},
        "reflection": {"enabled": False},
        "core_shadow_enable": False,
        "core_recall_pilot_enable": False,
        "core_shadow_subject_map": "{}",
    }
    config.update(overrides)
    return config


def policy_payload(decision, *, evidence=None, missing=None,
                   clarify="", blank=""):
    return {
        "decision": decision,
        "evidence": evidence or [],
        "missing": missing or [],
        "render": {"clarify": clarify, "blank": blank},
    }


def acceptance() -> dict:
    base.install_astrbot_stubs()
    tmp = Path(tempfile.mkdtemp(prefix="stage3-pilot-"))
    os.environ["CYRENE_DB"] = str(tmp / "plugin.db")
    plugin_mod = base.load_plugin_module()
    private_recall = plugin_mod.private_recall

    checks: list[dict] = []

    def check(name, ok, detail=None):
        checks.append({"name": name, "ok": bool(ok), "detail": detail or {}})

    def make_plugin(config=None):
        return plugin_mod.CyreneMemoryPlugin(
            types.SimpleNamespace(), make_config(**(config or {}))
        )

    def attach(pilot, plugin, provider):
        plugin.private_pilot = private_recall.PrivateRecallPilot(
            enabled=pilot,
            subject_map=AUTHORIZED,
            provider=provider,
        )
        return plugin

    def legacy_block(plugin):
        async def legacy(user_id, query="", event=None):
            return "LEGACY-BLOCK"

        plugin._build_memory_block = legacy
        return plugin

    # 1) 默认关闭：配置文件不带开关时，pilot 存在但关闭，走老链路
    plugin = make_plugin()
    check(
        "default_off_builds_disabled_pilot",
        plugin.private_pilot is not None and plugin.private_pilot.enabled is False,
        {"enabled": getattr(plugin.private_pilot, "enabled", None)},
    )
    calls: list = []
    attach(False, plugin, lambda request: calls.append(request) or None)
    legacy_block(plugin)
    event = make_event()
    req = types.SimpleNamespace(prompt="ORIGINAL")
    run(plugin.on_llm_request(event, req))
    check(
        "default_off_keeps_original_reply_path",
        req.prompt == "LEGACY-BLOCK\n\nORIGINAL"
        and calls == []
        and plugin.private_pilot.skips.get("switch_off") == 1,
        {"prompt": req.prompt, "provider_calls": len(calls)},
    )

    # 2) 未授权跳过：群聊 / 未知身份都不调用策略源，走原有回复链路
    plugin = make_plugin()
    calls = []
    attach(True, plugin, lambda request: calls.append(request) or policy_payload(
        "answer", evidence=[{"evidence_id": "ev", "text": "x",
                             "source_ref": "r"}]))
    req = types.SimpleNamespace(prompt="ORIGINAL")
    run(plugin.on_llm_request(make_event(message_type="GroupMessage"), req))
    check(
        "unauthorized_group_skips_policy",
        req.prompt == "ORIGINAL" and calls == [],
        {"prompt": req.prompt, "provider_calls": len(calls)},
    )

    plugin = legacy_block(make_plugin())
    calls = []
    attach(True, plugin, lambda request: calls.append(request) or policy_payload(
        "answer", evidence=[{"evidence_id": "ev", "text": "x",
                             "source_ref": "r"}]))
    req = types.SimpleNamespace(prompt="ORIGINAL")
    run(plugin.on_llm_request(
        make_event(sender_id="synthetic-unknown"), req))
    check(
        "unauthorized_actor_skips_policy",
        req.prompt == "LEGACY-BLOCK\n\nORIGINAL" and calls == [],
        {"prompt": req.prompt, "provider_calls": len(calls),
         "skips": dict(plugin.private_pilot.skips)},
    )

    # 3) 选定证据实际进入回复：只出现选定证据与可回查引用
    plugin = make_plugin()
    async def must_not_build(*_a, **_kw):
        raise AssertionError("pilot evidence path must not call legacy block")

    plugin._build_memory_block = must_not_build
    attach(True, plugin, lambda _r: policy_payload(
        "answer",
        evidence=[
            {"evidence_id": "ev-1",
             "text": "SYNTHETIC-SELECTED-EVIDENCE",
             "source_ref": "core:mem:selected"},
        ],
    ))
    event = make_event()
    req = types.SimpleNamespace(prompt="ORIGINAL")
    run(plugin.on_llm_request(event, req))
    check(
        "selected_evidence_enters_reply",
        "SYNTHETIC-SELECTED-EVIDENCE" in req.prompt
        and "[core:mem:selected]" in req.prompt
        and "只允许使用下列已选定证据回答" in req.prompt
        and "SYNTHETIC-UNSELECTED-EVIDENCE" not in req.prompt,
        {"prompt_chars": len(req.prompt), "prompt": req.prompt},
    )

    # 4) 部分支持：选定证据 + 缺项与选项
    plugin = make_plugin()
    plugin._build_memory_block = must_not_build
    attach(True, plugin, lambda _r: policy_payload(
        "partial",
        evidence=[{"evidence_id": "ev-p",
                   "text": "SYNTHETIC-PARTIAL-EVIDENCE",
                   "source_ref": "core:mem:partial"}],
        missing=[{"slot": "SYNTHETIC-SLOT", "options": ["option-a", "option-b"]}],
    ))
    req = types.SimpleNamespace(prompt="ORIGINAL")
    run(plugin.on_llm_request(make_event(), req))
    check(
        "partial_support_shows_evidence_and_gaps",
        "SYNTHETIC-PARTIAL-EVIDENCE" in req.prompt
        and "部分支持" in req.prompt
        and "SYNTHETIC-SLOT" in req.prompt
        and "option-a / option-b" in req.prompt,
        {"prompt": req.prompt},
    )

    # 5) 澄清：请求前直发并停止事件，prompt 不变，模型不会被调用
    plugin = make_plugin()
    plugin._build_memory_block = must_not_build
    attach(True, plugin, lambda _r: policy_payload(
        "clarify", clarify="SYNTHETIC-CLARIFY-RENDER"))
    event = make_event()
    req = types.SimpleNamespace(prompt="ORIGINAL")
    run(plugin.on_llm_request(event, req))
    check(
        "clarify_direct_send_stops_before_model",
        event.stopped
        and event.sent == ["SYNTHETIC-CLARIFY-RENDER"]
        and req.prompt == "ORIGINAL"
        and plugin._pilot_direct == {},
        {"stopped": event.stopped, "sent": event.sent, "prompt": req.prompt},
    )

    # 6) 留白：同上，直接发出 blank 渲染并跳过模型
    plugin = make_plugin()
    plugin._build_memory_block = must_not_build
    attach(True, plugin, lambda _r: policy_payload(
        "blank", blank="SYNTHETIC-BLANK-RENDER"))
    event = make_event()
    req = types.SimpleNamespace(prompt="ORIGINAL")
    run(plugin.on_llm_request(event, req))
    check(
        "blank_direct_send_stops_before_model",
        event.stopped
        and event.sent == ["SYNTHETIC-BLANK-RENDER"]
        and req.prompt == "ORIGINAL"
        and plugin._pilot_direct == {},
        {"stopped": event.stopped, "sent": event.sent, "prompt": req.prompt},
    )

    # 7) 异常回退：策略源抛错 / 策略结构不合法都回到老链路，不抛出
    def boom(_request):
        raise RuntimeError("synthetic boom")

    plugin = legacy_block(make_plugin())
    attach(True, plugin, boom)
    req = types.SimpleNamespace(prompt="ORIGINAL")
    run(plugin.on_llm_request(make_event(), req))
    check(
        "policy_exception_falls_back",
        req.prompt == "LEGACY-BLOCK\n\nORIGINAL"
        and plugin.private_pilot.failures.get("RuntimeError") == 1,
        {"prompt": req.prompt, "failures": plugin.private_pilot.failures},
    )

    plugin = legacy_block(make_plugin())
    attach(True, plugin, lambda _r: {"decision": "unknown"})
    req = types.SimpleNamespace(prompt="ORIGINAL")
    run(plugin.on_llm_request(make_event(), req))
    check(
        "invalid_policy_falls_back",
        req.prompt == "LEGACY-BLOCK\n\nORIGINAL"
        and plugin.private_pilot.skips.get("policy_decision_invalid") == 1,
        {"prompt": req.prompt, "skips": plugin.private_pilot.skips},
    )

    # 8) 首版回答策略：answer 无证据时留白，直发并跳过模型
    plugin = make_plugin()
    plugin._build_memory_block = must_not_build
    attach(True, plugin, lambda _r: policy_payload("answer", evidence=[]))
    event = make_event()
    req = types.SimpleNamespace(prompt="ORIGINAL")
    run(plugin.on_llm_request(event, req))
    check(
        "insufficient_evidence_uses_blank_without_model",
        event.stopped
        and event.sent == [plugin_mod.private_recall.DEFAULT_BLANK_TEXT]
        and req.prompt == "ORIGINAL"
        and "只允许使用" not in req.prompt,
        {"stopped": event.stopped, "sent": event.sent, "prompt": req.prompt},
    )

    result = {
        "issue": ISSUE_URL,
        "generated_at": datetime.now(UTC).isoformat(),
        "python": sys.version,
        "synthetic_fixtures": True,
        "core_wheel_exercised": False,
        "core_wheel_sha256": base.EXPECTED_WHEEL_SHA256,
        "plugin_commit": git_head(),
        "checks": checks,
        "rerun": (
            "python tests/acceptance/stage3_private_recall_pilot.py "
            "--json tests/acceptance/stage3_private_recall_pilot_result.json"
        ),
        "rollback": [
            "core_recall_pilot_enable=false（立即恢复原回复链路）",
            f"git revert {git_head()}（回退接线代码）",
        ],
    }
    result["result"] = "pass" if all(c["ok"] for c in checks) else "fail"
    result["all_checks_passed"] = result["result"] == "pass"
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", default=str(DEFAULT_JSON))
    args = parser.parse_args(argv)

    payload = acceptance()
    out = Path(args.json).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"result: {payload['result']}")
    print(f"checks: {sum(1 for c in payload['checks'] if c['ok'])}/"
          f"{len(payload['checks'])} passed")
    print(f"json: {out}")
    for item in payload["checks"]:
        mark = "PASS" if item["ok"] else "FAIL"
        print(f"  [{mark}] {item['name']}")
    return 0 if payload["all_checks_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
