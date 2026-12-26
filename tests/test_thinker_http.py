"""Loopback-only R2 acceptance. The model stalls until both real R1 paths return."""

from __future__ import annotations

import asyncio
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import sys
from threading import Thread
from urllib.parse import urlencode

OWNER = "synthetic-thinker"
BRIDGE = "r2" + "b" * 40
IDENTITY = {"platform_id": "test-instance", "sender_id": OWNER, "session_id": "s-demo"}


def test_manual_thinker_http_is_private_and_does_not_hold_chat_lock(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    monkeypatch.setenv("CYRENE_ASTRBOT_BRIDGE_TOKEN", BRIDGE)
    monkeypatch.delenv("CYRENE_MODEL_API_KEY", raising=False)
    from standalone import BRIDGE_PATH, PAGE_API_PREFIX, LocalChat, LocalHTTPServer

    settings = {
        "owner_user_id": OWNER,
        "models": {"default": {"model": "fixture", "base_url": "http://127.0.0.1:1/v1"}},
        "memory": {
            "reflection": {"enabled": False},
            "embedding": {"enabled": False},
            "memory_injection": {"enabled": False},
            "core_shadow_enable": False,
            "core_recall_pilot_enable": False,
        },
        "astrbot_bridge": {
            "enabled": True, "platform_id": IDENTITY["platform_id"], "sender_id": OWNER
        },
        "thinker": {
            "enabled": True, "model": "default", "timeout_seconds": 30,
            "scopes": {"demo": {
                "event_ids": [1], "task_ids": [], "since": 0, "until": 4102444800,
            }},
        },
    }
    submission = {
        "scope_id": "demo", "question": "为什么改方案？上线了吗？",
        "request_id": "eac7aad927a540c4975764a4c389ff64",
    }
    prefix = PAGE_API_PREFIX + "/thinker_"

    async def exercise():
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def stalled_model(self, messages, tools=None, *, use_system_prompt=False):
            calls.append((messages, tools))
            if len(messages) == 1:
                assert messages == [{"role": "user", "content": "Reply with OK only."}]
                return {"content": "OK"}
            entered.set()
            await release.wait()
            return {"content": json.dumps({
                "reason": "原方案启动较慢",
                "conclusion": "改为按需加载",
                "unknown": "无法确认是否上线",
                "refs": ["event:1"],
            }, ensure_ascii=False)}

        model_class = sys.modules[LocalChat.__module__].ChatModel
        monkeypatch.setattr(model_class, "complete", stalled_model)
        chat = LocalChat(tmp_path, settings)
        try:
            with closing(sqlite3.connect(tmp_path / "cyrene_memory.db")) as db:
                db.executemany(
                    "INSERT INTO event_stream(id,user_id,role,content,created_at) "
                    "VALUES(?,?,'user',?,1700000000)",
                    [(1, OWNER, "原方案启动较慢，改为按需加载。"),
                     (2, OWNER, "out-of-scope-marker"),
                     (3, "other-owner", "other-owner-marker")],
                )
                db.commit()

            with LocalHTTPServer(0, chat) as server:
                def exchange(path, body, token):
                    headers = {"Content-Type": "application/json"}
                    if token:
                        headers["Authorization"] = "Bearer " + token
                    raw = json.dumps(body).encode() if body is not None else None
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=8)) as conn:
                        conn.request("POST" if raw else "GET", path, raw, headers)
                        response = conn.getresponse()
                        return response.status, json.loads(response.read())

                async def http(path, body=None, *, token=server.token, expect=(200,)):
                    status, result = await asyncio.to_thread(exchange, path, body, token)
                    assert status in expect, (path, status, result)
                    return result

                async def bridge(action, *, expect=(200,), **fields):
                    return await http(
                        BRIDGE_PATH, {**IDENTITY, "action": action, **fields},
                        token=BRIDGE, expect=expect,
                    )

                worker = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
                worker.start()
                try:
                    await http(prefix + "submit", submission, token=None, expect=(403,))
                    await http(prefix + "status", token=BRIDGE, expect=(403,))
                    assert (await http(prefix + "status"))["enabled"] is True
                    # Positive control proves that bridge credentials and page dispatch work.
                    stats = await bridge("page", method="GET", suffix="stats")
                    assert "tasks" in stats["data"]
                    await bridge("page", method="POST", suffix="thinker_submit",
                                 data=submission, expect=(403, 404))
                    assert not calls
                    submitted = await http(prefix + "submit", submission)
                    run_id = submitted["run_id"]
                    assert run_id
                    await asyncio.wait_for(entered.wait(), timeout=8)
                    assert len(calls) == 1
                    messages, tools = calls[0]
                    assert not tools
                    prompt = json.dumps(messages, ensure_ascii=False)
                    assert "按需加载" in prompt
                    assert "out-of-scope-marker" not in prompt
                    assert "other-owner-marker" not in prompt

                    # Both calls must finish before the model is allowed to respond.
                    prepared = await bridge("prepare", text="普通对话正控")
                    assert "prefix" in prepared and prepared.get("direct") is None
                    assert "tasks" in await http(PAGE_API_PREFIX + "/stats")
                    assert not release.is_set()
                    assert (await http(prefix + "submit", submission))["run_id"] == run_id
                    release.set()

                    result_path = prefix + "result?" + urlencode({"run_id": run_id})

                    async def wait_result():
                        while True:
                            result = await http(result_path)
                            if result["status"] not in {"running", "accepted"}:
                                return result
                            await asyncio.sleep(0.02)

                    result = await asyncio.wait_for(wait_result(), timeout=8)
                    assert result["status"] == "completed", result
                    assert result["conclusion"] == "改为按需加载"
                    assert result["sources"][0]["ref"] == "event:1"
                    assert "启动较慢" in result["sources"][0]["quote"]
                    assert len(calls) == 1
                    await bridge("page", method="GET", suffix="thinker_result",
                                 params={"run_id": run_id}, expect=(403, 404))
                    await bridge("page", method="POST", suffix="thinker_probe",
                                 data={"request_id": "probe"}, expect=(403, 404))
                    await http(prefix + "probe", {"request_id": "probe", "scope_id": "demo"},
                               expect=(400,))
                    assert len(calls) == 1
                    await chat.thinker.active
                    probe = await http(prefix + "probe", {"request_id": "probe"})
                    await chat.thinker.active
                    checked = await http(prefix + "result?run_id=" + probe["run_id"])
                    assert checked["status"] == "completed" and not checked["sources"]
                    assert len(calls) == 2
                finally:
                    release.set()
                    await asyncio.to_thread(server.shutdown)
                    worker.join()
        finally:
            await chat.close()

    asyncio.run(exercise())
