"""Real loopback HTTP, real scheduler, virtual due date, no external network."""
import asyncio
from contextlib import closing
from http.client import HTTPConnection
import json
import sqlite3
import sys
from threading import Thread

from test_r2101_execution import OWNER, FINAL, settings
from test_wake_plans import ONCE, NOW


def test_authenticated_wake_with_browser_gone(tmp_path, monkeypatch):
    from standalone import BRIDGE_PATH, PAGE_API_PREFIX, LocalChat, LocalHTTPServer

    bridge = "local" + "b" * 48
    monkeypatch.setenv("CYRENE_ASTRBOT_BRIDGE_TOKEN", bridge)
    monkeypatch.delenv("CYRENE_MODEL_API_KEY", raising=False)
    cfg = {"owner_user_id": OWNER,
           "models": {"default": {"model": "fixture", "base_url": "http://127.0.0.1:1/v1"}},
           "memory": {"reflection": {"enabled": False}, "embedding": {"enabled": False},
                      "memory_injection": {"enabled": False}, "core_shadow_enable": False,
                      "core_recall_pilot_enable": False},
           "astrbot_bridge": {"enabled": True, "platform_id": "fixture", "sender_id": OWNER},
           "thinker": {**settings(), "model": "default",
                       "scheduler": {"enabled": True, "plans": {"enabled": True}}}}

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def model(self, messages, tools=None, **kwargs):
            try:
                data = json.loads(messages[-1]["content"])
            except ValueError:
                return {"content": "ordinary"}
            calls.append(data["question"])
            entered.set()
            await release.wait()
            return {"content": json.dumps(FINAL)}

        monkeypatch.setattr(sys.modules[LocalChat.__module__].ChatModel, "complete", model)
        chat = LocalChat(tmp_path, cfg)
        scheduler = chat.thinker.scheduler
        scheduler.store.clock = lambda: NOW
        prefix = PAGE_API_PREFIX + "/thinker_"
        try:
            with closing(sqlite3.connect(tmp_path / "cyrene_memory.db")) as db:
                db.execute("INSERT INTO event_stream(id,user_id,role,content,created_at) VALUES(1,?,'user','blue',5)", (OWNER,))
                db.commit()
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
                    await request(prefix + "schedule_create", ONCE, "", (403,))
                    await request(prefix + "schedules", None, bridge, (403,))
                    await request(BRIDGE_PATH, dict(identity, action="page", method="GET",
                                  suffix="thinker_schedules"), bridge, (403, 404))
                    assert not (await request(prefix + "schedules"))["plans"]
                    plan = await request(prefix + "schedule_create", ONCE)
                    for action in ("pause", "resume"):
                        await request(prefix + "schedule_control", dict(plan_id=plan["plan_id"], action=action))
                    # No more dashboard traffic until the provider sees the job.
                    scheduler.store.clock = lambda: NOW + 61
                    await asyncio.wait_for(entered.wait(), 6)
                    assert (await request("/api/chat", {"session": "a"*32, "text": "hello"}))["reply"] == "ordinary"
                    assert "prefix" in await request(BRIDGE_PATH, dict(identity, action="prepare", text="hello"), bridge)
                    release.set()
                    async with asyncio.timeout(5):
                        while True:
                            rec = (await request(prefix + "schedules"))["history"][0]
                            if rec["status"] == "completed":
                                break
                            await asyncio.sleep(.05)
                    assert rec["action"] == "queued" and rec["plan_id"] == plan["plan_id"]
                    assert calls == [ONCE["question"]]
                finally:
                    release.set()
                    await asyncio.to_thread(server.shutdown)
                    thread.join()
        finally:
            await chat.close()

    asyncio.run(run())
