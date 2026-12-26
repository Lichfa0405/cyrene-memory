"""Run the standalone candidate on temporary synthetic data with no external model.

python tests/thinker_demo.py
python tests/thinker_demo.py --screenshots   # requires Playwright and Chromium
"""

import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from standalone import LocalChat, LocalHTTPServer

SETTINGS = {
    "owner_user_id": "demo",
    "models": {"default": {"model": "synthetic-only", "base_url": "http://127.0.0.1:1"}},
    "memory": {"embedding": {"enabled": False}, "reflection": {"enabled": False}},
    "thinker": {"enabled": True, "model": "default", "timeout_seconds": 15,
                "scopes": {"demo": {"event_ids": [1, 2], "task_ids": [],
                                    "since": 0, "until": 4102444800}}},
}


async def respond(messages, tools=None, **kwargs):
    assert not tools
    if messages == [{"role": "user", "content": "Reply with OK only."}]:
        return {"content": "OK"}
    evidence = json.loads(messages[-1]["content"])["evidence"]
    assert [row["ref"] for row in evidence] == ["event:1", "event:2"]
    await asyncio.sleep(0.25)
    return {"content": json.dumps({
        "reason": "原方案要求启动时加载全部材料，导致打开面板时等待过长。",
        "conclusion": "已决定将资料加载方式改为按需读取。",
        "unknown": "没有部署回执，无法确认是否已经上线。",
        "refs": ["event:1", "event:2"],
    }, ensure_ascii=False)}


async def screenshots(url):
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            page = await browser.new_page(viewport={"width": 1420, "height": 940})
            await page.goto(url)
            await page.locator('[data-tab="thinker"]').click()
            await page.get_by_label("思考问题").fill("为什么上次改了方案，后来上线了吗？")
            await page.get_by_role("button", name="开始思考").click()
            await page.get_by_text("没有部署回执，无法确认是否已经上线。", exact=True).wait_for()
            assert await page.locator("#panel-thinker blockquote").count() == 2
            await page.screenshot(path="thinker-desktop.png", full_page=True)
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.screenshot(path="thinker-mobile.png", full_page=True)
        finally:
            await browser.close()


async def run(directory):
    app = LocalChat(directory, SETTINGS)
    try:
        with closing(sqlite3.connect(directory / "cyrene_memory.db")) as db:
            db.executemany(
                "INSERT INTO event_stream(id,user_id,role,content,created_at) "
                "VALUES(?,'demo','user',?,?)",
                [(1, "先在启动时加载全部资料。", 1700000000),
                 (2, "打开面板要等好久，改成按需读取吧。", 1700000600)],
            )
            db.commit()
        with patch.object(app.thinker.model, "complete", new=respond), LocalHTTPServer(0, app) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"{server.origin}/dashboard#{server.token}"
                if "--screenshots" in sys.argv:
                    await screenshots(url)
                else:
                    print("合成演示，固定回答，退出后清空。请勿分享本机链接。", url, flush=True)
                    await asyncio.Event().wait()
            finally:
                await asyncio.to_thread(server.shutdown)
                thread.join()
    finally:
        await app.close()


if __name__ == "__main__":
    with TemporaryDirectory(prefix="cyrene-thinker-") as folder:
        try:
            asyncio.run(run(Path(folder)))
        except KeyboardInterrupt:
            pass
