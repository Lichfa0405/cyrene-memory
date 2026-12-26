"""Run R2.0-03 against fresh synthetic SQLite and an in-process model stub only.

python tests/thinker_r203_demo.py
python tests/thinker_r203_demo.py --screenshots --output-dir /tmp/r203-screenshots

The demo creates a temporary isolated instance. It never opens a model URL,
uses a production configuration, or reads a user database. The optional
browser test permits only loopback requests to this instance.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from standalone import LocalChat, LocalHTTPServer

OWNER = "fixture-reader"
PROJECT = "fixture-project"
OTHER = "fixture-other-project"
QUESTION = "为何调整加载方式？现在处于什么阶段？"
CONCLUSION = "已从启动加载调整为按需加载，当前仍待验收。"
UNKNOWN = "没有上线回执，无法确认是否已上线。"
SETTINGS = {
    "owner_user_id": OWNER,
    "models": {"default": {"model": "synthetic-r203", "base_url": "http://127.0.0.1:1/v1",
                           "api_key_env": "R203_DEMO_UNUSED_KEY"}},
    "memory": {"embedding": {"enabled": False}, "reflection": {"enabled": False}},
    "thinker": {"enabled": True, "model": "default", "timeout_seconds": 15,
                "retrieval": {"max_rounds": 3, "max_items": 30, "max_chars": 12000},
                "rates_per_million": {"default": {"currency": "CNY", "input": 1, "output": 2}},
                "scopes": {"demo-scope": {"sources": ["event", "l0", "l1", "l2", "task", "relationship"],
                    "since": 0, "until": 4102444800,
                    "projects": {PROJECT: ["event:1", "event:2", "event:3", "event:4", "event:5", "event:6",
                                           "l0:1", "l1:1", "l2:1", "task:1", "relationship:self"],
                                 OTHER: ["event:8"]}, "links": {"l2:1": ["event:1"]}}}},
}


def fixture(path):
    with closing(sqlite3.connect(path)) as db:
        db.executemany("INSERT INTO event_stream(id,user_id,role,content,created_at) VALUES(?,?,?,?,?)", [
            (1, OWNER, "user", "最初决定启动时加载所有材料；面板等待时间太长，改为按需加载。", 1700000000),
            (2, OWNER, "assistant", "已记录按需加载的新决定。", 1700000100),
            (3, OWNER, "user", "演示计划：先测试，不直接上线。", 1700000200),
            (4, OWNER, "assistant", "合成材料已整理。", 1700000300),
            (5, OWNER, "user", "下一步需要隔离环境验收。", 1700000400),
            (6, OWNER, "assistant", "等待验收，不视为已部署。", 1700000500),
            (7, "fixture-other-owner", "user", "OTHER_OWNER_MARKER", 1700001000),
            (8, OWNER, "user", "OTHER_PROJECT_MARKER", 1700001000),
        ])
        db.execute("INSERT INTO l0_profile(id,user_id,category,key,value,created_at,updated_at) VALUES(1,?,?,?,?,?,?)",
                   (OWNER, "测试", "验收偏好", "先验收后部署", 1700000200, 1700000500))
        db.execute("INSERT INTO l1_working(id,user_id,key,value,updated_at) VALUES(1,?,?,?,?)",
                   (OWNER, "当前计划", "隔离测试", 1700000600))
        db.execute("INSERT INTO l2_events(id,user_id,event_time,content,created_at) VALUES(1,?,?,?,?)",
                   (OWNER, 1700000800, "加载方式曾调整，需回查当时原话。", 1700000800))
        db.execute("INSERT INTO tasks(id,user_id,title,status,summary,created_at,updated_at) VALUES(1,?,?,?,?,?,?)",
                   (OWNER, "材料加载验证", "active", "当前待验收", 1700000200, 1700000900))
        db.execute("INSERT INTO relationship_state(user_id,stage,recent_mood,updated_at) VALUES(?,?,?,?)",
                   (OWNER, "合成示例", "平稳", 1700000700))
        db.commit()


class Reply(dict):
    pass


class Stub:
    def __init__(self):
        self.calls = []

    async def respond(self, messages, tools=None, **kwargs):
        assert not tools, "The model must have no tool capability"
        payload = json.loads(messages[-1]["content"])
        refs = {row["ref"] for row in payload["evidence"]}
        request = json.dumps(messages, ensure_ascii=False)
        assert "OTHER_OWNER_MARKER" not in request and "OTHER_PROJECT_MARKER" not in request
        if "event:1" not in refs:
            assert "l2:1" in refs
            answer = {"action": "query", "query": {"from_ref": "l2:1"}}
        else:
            assert "task:1" in refs
            answer = {"action": "final", "reason": "原始事件记载最初选择与后续调整，当前任务仍待验收。",
                      "conclusion": CONCLUSION, "unknown": UNKNOWN, "refs": ["event:1", "task:1"]}
        self.calls.append({"refs": sorted(refs), "action": answer["action"]})
        await asyncio.sleep(0.3)
        reply = Reply(content=json.dumps(answer, ensure_ascii=False))
        reply.info = {"provider_model": "synthetic-r203", "finish_reason": "stop", "http_status": 200,
                      "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}}
        return reply


async def screenshots(url, output, executable=None):
    from playwright.async_api import async_playwright
    output.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(**({"executable_path": executable} if executable else {}))
        try:
            context = await browser.new_context(viewport={"width": 1420, "height": 940})
            async def permit(route):
                request_url = urlsplit(route.request.url)
                same = urlsplit(url)
                if (request_url.scheme, request_url.netloc) == (same.scheme, same.netloc):
                    await route.continue_()
                else:
                    await route.abort()
            await context.route("**/*", permit)
            page = await context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto(url)
            await page.locator('[data-tab="thinker"]').click()
            await page.get_by_label("授权项目").select_option(PROJECT)
            await page.get_by_label("思考问题").fill(QUESTION)
            await page.get_by_role("button", name="开始思考").click()
            await page.get_by_text(UNKNOWN, exact=True).wait_for(timeout=15000)
            assert await page.get_by_text(CONCLUSION, exact=True).count() == 1
            assert await page.get_by_text("检索过程", exact=True).count() == 1
            assert await page.get_by_text("本次思考总用量", exact=True).count() == 1
            # Open evidence snippets so screenshots prove actual rendering.
            evidence = page.locator("#panel-thinker details")
            for i in range(await evidence.count()):
                item = evidence.nth(i)
                if await item.locator("blockquote").count():
                    await item.evaluate("el => el.open = true")
            await page.screenshot(path=output / "r203-desktop.png", full_page=True)
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.screenshot(path=output / "r203-mobile.png", full_page=True)
            assert not errors, errors
        finally:
            await browser.close()


async def run(directory, args):
    app = LocalChat(directory, SETTINGS)
    try:
        assert app.thinker is not None, "Thinker configuration was not accepted"
        path = directory / "cyrene_memory.db"
        fixture(path)
        before = sha256(path.read_bytes()).hexdigest()
        stub = Stub()
        with patch.object(app.thinker.model, "complete", new=stub.respond), LocalHTTPServer(0, app) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"{server.origin}/dashboard#{server.token}"
                if args.screenshots:
                    await screenshots(url, args.output_dir, args.chromium)
                else:
                    req = {"request_id": "demo-1", "scope_id": "demo-scope", "question": QUESTION,
                           "filters": {"project": PROJECT}}
                    ticket = await app.thinker.request("POST", "submit", {}, req)
                    await asyncio.wait_for(app.thinker.active, timeout=15)
                    result = app.thinker.archive.read(ticket["run_id"])
                    assert result["status"] == "completed", result
                    print(json.dumps(result, ensure_ascii=False, indent=2))
                assert [call["action"] for call in stub.calls] == ["query", "final"], stub.calls
                assert sha256(path.read_bytes()).hexdigest() == before, "Memory DB bytes changed"
                print("合成演示通过：追加检索、原文复核、两次模型替身调用、业务库零写入。")
            finally:
                await asyncio.to_thread(server.shutdown)
                thread.join()
    finally:
        await app.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", action="store_true")
    parser.add_argument("--output-dir", type=Path, default=Path.cwd())
    parser.add_argument("--chromium", default=os.getenv("R203_CHROMIUM"))
    args = parser.parse_args()
    with TemporaryDirectory(prefix="cyrene-r203-synthetic-") as folder:
        asyncio.run(run(Path(folder), args))
