"""Real loopback HTTP, real scheduler, manual batch, no external network."""
import asyncio
from contextlib import closing
from http.client import HTTPConnection
import json
import sqlite3
import sys
from threading import Thread

import pytest
from test_r2101_execution import OWNER
from test_reflection_flow import config
from unittest.mock import patch
from storage import CyreneStorage


@pytest.mark.parametrize("legacy", [True, False])
def test_authenticated_reflect(tmp_path, monkeypatch, legacy):
    from standalone import BRIDGE_PATH, PAGE_API_PREFIX, LocalChat, LocalHTTPServer

    bridge = "local" + "b" * 48
    monkeypatch.setenv("CYRENE_ASTRBOT_BRIDGE_TOKEN", bridge)
    monkeypatch.delenv("CYRENE_MODEL_API_KEY", raising=False)
    cfg = {"owner_user_id": OWNER,
           "models": {"default": {"model": "fixture", "base_url": "http://127.0.0.1:1/v1"}},
           "memory": {"reflection": {"enabled": legacy, "mode": "legacy" if legacy else "thinker_review"}, "embedding": {"enabled": False},
                      "memory_injection": {"enabled": False}, "core_shadow_enable": False,
                      "core_recall_pilot_enable": False},
           "astrbot_bridge": {"enabled": True, "platform_id": "fixture", "sender_id": OWNER},
           "thinker": {**config(), "model": "default",
                       "scheduler": {"enabled": True, "plans": {"enabled": True}}}}

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def model(self, messages, tools=None, **kwargs):
            try:
                data = json.loads(messages[-1]["content"])
            except ValueError:
                return {"content": "ordinary"}
            calls.append(data)
            entered.set()
            await release.wait()
            return {"content": json.dumps(dict(outcome="no_change", reason="ok", claims=[]))}

        monkeypatch.setattr(sys.modules[LocalChat.__module__].ChatModel, "complete", model)
        chat = LocalChat(tmp_path, cfg)
        scheduler = chat.thinker.scheduler
        prefix = PAGE_API_PREFIX + "/thinker_"
        try:
            store = CyreneStorage(str(tmp_path / "cyrene_memory.db"))
            with patch("storage.time.time", return_value=5):
                assert store.append_chat_turn(OWNER, "synthetic", "blue")[0] == 1
            with LocalHTTPServer(0, chat) as server:
                def send(path, body, token):
                    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as conn:
                        raw = json.dumps(body).encode() if body is not None else None
                        conn.request("POST" if raw else "GET", path, raw, headers)
                        response = conn.getresponse()
                        return response.status, json.loads(response.read())

                async def request(path, body=None, token=server.token, expect=(200,)):
                    code, result = await asyncio.to_thread(send, path, body, token)
                    assert code in expect, (path, code, result)
                    return result

                thread = Thread(target=server.serve_forever, args=(.05,), daemon=True)
                thread.start()
                identity = dict(platform_id="fixture", sender_id=OWNER, session_id="synthetic")
                try:
                    body = {"batch_id": "sample"}
                    await request(prefix + "reflect", body, "", (403,))
                    await request(prefix + "reflect", body, bridge, (403,))
                    await request(BRIDGE_PATH, dict(identity, action="page", method="POST",
                                  suffix="thinker_reflect", data=body), bridge, (400, 403, 404))
                    status = await request(prefix + "status")
                    if legacy:
                        assert not status["reflection_batches"]
                        await request(prefix + "reflect", body, expect=(400, 404))
                        assert not calls
                        return
                    for bad in ({"batch_id": "missing"}, {**body, "refs": ["event:2"]},
                                {**body, "system_prompt": "custom"}, {**body, "project": "y"}):
                        await request(prefix + "reflect", bad, expect=(400,))
                    assert not calls
                    job = await request(prefix + "reflect", body)
                    await asyncio.wait_for(entered.wait(), 5)
                    assert (await request("/api/chat", {"session": "a"*32, "text": "hello"}))["reply"] == "ordinary"
                    assert "prefix" in await request(BRIDGE_PATH, dict(identity, action="prepare", text="hello"), bridge)
                    release.set()
                    async with asyncio.timeout(5):
                        while True:
                            rec = scheduler.store.get(job["job_id"])
                            if rec["status"] not in ("queued", "running"):
                                break
                            await asyncio.sleep(.05)
                    assert rec["status"] == "completed"
                    assert len(calls) == 1
                finally:
                    release.set()
                    await asyncio.to_thread(server.shutdown)
                    thread.join()
        finally:
            await chat.close()

    asyncio.run(run())
