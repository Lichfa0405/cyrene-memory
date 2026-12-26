"""Synthetic local HTTP queue demo (no external model, configured endpoint or user files).

Run python tests/thinker_r2101_demo.py from an isolated checkout with the
matching Core and installed dependencies. Each run creates a temporary DB.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from standalone import PAGE_API_PREFIX, LocalChat, LocalHTTPServer

OWNER = "r2101-synthetic"
SETTINGS = {
    "owner_user_id": OWNER,
    "models": {"default": {"model": "synthetic-only",
                           "base_url": "http://127.0.0.1:1/v1",
                           "api_key_env": "R2101_UNUSED_KEY"}},
    "memory": {"embedding": {"enabled": False}, "reflection": {"enabled": False}},
    "thinker": {
        "enabled": True, "model": "default", "timeout_seconds": 30,
        "rates_per_million": {"default": {"currency": "CNY", "input": 1, "output": 2}},
        "scopes": {"demo": {"event_ids": [1], "task_ids": [], "since": 0, "until": 4102444800}},
        "scheduler": {"enabled": True, "concurrency": 1, "queue_limit": 8,
                      "lease_seconds": 15, "poll_seconds": 0.25},
    },
}
PREFIX = PAGE_API_PREFIX + "/thinker_"
TERMINAL = {"completed", "insufficient", "failed", "cancelled", "timed_out", "interrupted", "review"}


class Reply(dict):
    pass


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


async def run(directory):
    calls = []
    entered, release = asyncio.Event(), asyncio.Event()

    async def fixture_model(self, messages, tools=None, **kwargs):
        require(not tools, "unexpected tool request")
        payload = json.loads(messages[-1]["content"])
        question = payload["question"]
        require([row["ref"] for row in payload["evidence"]] == ["event:1"],
                "unexpected evidence scope")
        require("forbidden-fixture-marker" not in json.dumps(messages), "scope marker leaked")
        calls.append(question)
        if question == "synthetic first":
            entered.set()
            await release.wait()
        await asyncio.sleep(.05)
        result = Reply(content=json.dumps({"reason": "fixture event records the decision",
                                            "conclusion": "approve the synthetic draft",
                                            "unknown": "deployment not verified",
                                            "refs": ["event:1"]}))
        result.info = {"provider_model": "synthetic-only", "finish_reason": "stop",
                       "http_status": 200, "usage": {"prompt_tokens": 100,
                                                      "completion_tokens": 20, "total_tokens": 120}}
        return result

    # Patch class before LocalChat builds its isolated client(s).
    model_class = sys.modules[LocalChat.__module__].ChatModel
    with patch.object(model_class, "complete", new=fixture_model):
        app = LocalChat(directory, SETTINGS)
        try:
            require(app.thinker is not None, "thinker not initialized")
            memory = directory / "cyrene_memory.db"
            with closing(sqlite3.connect(memory)) as db:
                db.executemany(
                    "INSERT INTO event_stream(id,user_id,role,content,created_at) VALUES(?,?,'user',?,1700000000)",
                    [(1, OWNER, "仅批准合成草稿，未部署。"), (2, "synthetic-other", "forbidden-fixture-marker")])
                db.commit()
            before = sha256(memory.read_bytes()).hexdigest()
            with LocalHTTPServer(0, app) as server:
                thread = Thread(target=server.serve_forever, args=(.05,), daemon=True)
                thread.start()

                def exchange(suffix, body=None, authenticated=True):
                    headers = {"Content-Type": "application/json"}
                    if authenticated:
                        headers["Authorization"] = "Bearer " + server.token
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=8)) as conn:
                        conn.request("POST" if body is not None else "GET", PREFIX + suffix,
                                     json.dumps(body).encode() if body is not None else None, headers)
                        response = conn.getresponse()
                        return response.status, json.loads(response.read())

                async def request(suffix, body=None, *, authenticated=True, expect=200):
                    status, result = await asyncio.to_thread(exchange, suffix, body, authenticated)
                    require(status == expect, f"unexpected HTTP status for {suffix}: {status}")
                    return result

                async def submit(key, question):
                    return await request("job_submit", {"request_id": key, "scope_id": "demo",
                                                        "question": question})

                async def detail(job):
                    return await request("job_detail?" + urlencode({"job_id": job}))

                async def wait_job(job):
                    async def poll():
                        while True:
                            row = await detail(job)
                            status = row.get("status")
                            if status in TERMINAL:
                                return row
                            await asyncio.sleep(.05)
                    return await asyncio.wait_for(poll(), 20)

                try:
                    await request("job_status", authenticated=False, expect=403)
                    require((await request("job_status"))["enabled"], "scheduler not enabled")
                    await asyncio.sleep(.3)
                    require(not calls, "idle modeled work")
                    first = await submit("demo-a", "synthetic first")
                    first_id = first["job_id"]
                    # Each HTTP exchange closes its client connection; no request
                    # or polling connection is needed for background execution.
                    await asyncio.wait_for(entered.wait(), 8)
                    second = await submit("demo-b", "synthetic second")
                    third = await submit("demo-c", "synthetic urgent")
                    fourth = await submit("demo-d", "synthetic cancel")
                    duplicate = await submit("demo-a", "synthetic first")
                    require(duplicate["job_id"] == first_id, "duplicate not deduplicated")
                    await request("job_expedite", {"job_id": third["job_id"]})
                    await request("job_cancel", {"job_id": fourth["job_id"]})
                    require((await detail(second["job_id"]))["status"] == "queued", "second not queued")
                    release.set()
                    # Poll only after the connection has been idle; server owns work.
                    await asyncio.sleep(.8)
                    rows = [await wait_job(job["job_id"]) for job in (first, second, third, fourth)]
                    require([row["status"] for row in rows] ==
                            ["completed", "completed", "completed", "cancelled"], "unexpected terminal status")
                    require(calls == ["synthetic first", "synthetic urgent", "synthetic second"],
                            f"queue order or duplicate dispatch: {calls}")
                    await asyncio.sleep(.3)
                    require(len(calls) == 3, "idle duplicate model work")
                    require(sha256(memory.read_bytes()).hexdigest() == before, "business DB changed")
                    print(json.dumps({
                        "jobs": [{"question": item, "status": row["status"]}
                                 for item, row in zip(("first", "normal", "urgent", "cancelled"), rows)],
                        "model_order": calls,
                        "synthetic_model_calls": len(calls),
                        "paid_api_calls": 0,
                        "memory_unchanged": True,
                        "duplicate_same_job_id": True,
                        "dashboard_token_required": True,
                    }, indent=2, ensure_ascii=False))
                finally:
                    release.set()
                    await asyncio.to_thread(server.shutdown)
                    thread.join()
        finally:
            await app.close()


if __name__ == "__main__":
    with TemporaryDirectory(prefix="cyrene-r2101-demo-") as tmp:
        asyncio.run(run(Path(tmp)))
