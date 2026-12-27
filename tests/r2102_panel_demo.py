"""Optional isolated dashboard acceptance; requires Playwright and Chromium."""
import argparse
import asyncio
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from standalone import LocalChat, LocalHTTPServer
from thinker_r203_demo import SETTINGS, PROJECT, QUESTION, Stub, fixture


async def demo(directory, args):
    from playwright.async_api import async_playwright, expect

    settings = deepcopy(SETTINGS)
    settings["thinker"]["scheduler"] = {"enabled": True, "plans": {"enabled": True}}
    app = LocalChat(directory, settings)
    db = directory / "cyrene_memory.db"
    stub = Stub()

    async def model(self, messages, **kwargs):
        return await stub.respond(messages, **kwargs)

    try:
        fixture(db)
        before = sha256(db.read_bytes()).digest()
        scheduler = app.thinker.scheduler
        assert scheduler.planner
        args.output_dir.mkdir(parents=True, exist_ok=True)
        with patch.object(type(app.context.models["default"]), "complete", model), LocalHTTPServer(0, app) as server:
            host = Thread(target=server.serve_forever, args=(.05,), daemon=True)
            host.start()
            try:
                async with async_playwright() as pw:
                    options = {"executable_path": args.chromium} if args.chromium else {}
                    browser = await pw.chromium.launch(**options)
                    try:
                        ctx = await browser.new_context(viewport={"width":1420, "height":940},
                                                        timezone_id="Asia/Shanghai")
                        errors = []

                        async def local(route):
                            url = urlsplit(route.request.url)
                            if url.scheme == "http" and url.netloc == server.host:
                                return await route.continue_()
                            await route.abort()

                        await ctx.route("**/*", local)

                        async def open_page():
                            page = await ctx.new_page()
                            page.on("pageerror", lambda exc: errors.append(str(exc)))
                            page.on("dialog", lambda d: d.accept())
                            await page.goto(server.origin + "/dashboard#" + server.token)
                            await page.locator('[data-tab="thinker"]').click()
                            region = page.locator('article[aria-label="唤醒计划"]')
                            await expect(region.get_by_text("用上方问题创建计划")).to_be_visible()
                            return page, region

                        page, region = await open_page()
                        await page.get_by_label("授权项目").select_option(PROJECT)
                        await page.get_by_label("思考问题").fill(QUESTION)
                        await region.get_by_text("用上方问题创建计划").click()
                        await region.get_by_label("唤醒方式").select_option("nightly")
                        tomorrow = await page.evaluate("""() => new Date(Date.now()+86400000+28800000)
                            .toISOString().slice(0,16)""")
                        await region.get_by_label("首次唤醒").fill(tomorrow)
                        await region.get_by_label("唤醒原因").fill("核对新增验收材料")
                        await region.get_by_role("button", name="创建计划", exact=True).click()
                        await region.get_by_role("button", name="暂停", exact=True).click()
                        await region.get_by_role("button", name="恢复", exact=True).click()
                        await expect(region.get_by_role("button", name="暂停", exact=True)).to_be_visible()
                        await page.close()
                        info = await asyncio.to_thread(scheduler.planner.listing)
                        plan, = info["plans"]
                        assert plan["filters"]["project"] == PROJECT and plan["status"] == "active"
                        scheduler.store.clock = lambda: plan["due_at"] + 1
                        async with asyncio.timeout(15):
                            while True:
                                snap = await asyncio.to_thread(scheduler.planner.listing)
                                if snap["history"][0]["status"] == "completed":
                                    break
                                await asyncio.sleep(.1)
                        scheduler.store.clock = lambda: plan["due_at"] + 86401
                        async with asyncio.timeout(10):
                            while (await asyncio.to_thread(scheduler.planner.listing))["history"][0]["action"] != "unchanged":
                                await asyncio.sleep(.1)
                        page, region = await open_page()
                        await region.get_by_text("最近唤醒记录").click()
                        await expect(region.get_by_text("材料无变化", exact=False)).to_be_visible()
                        assert [c["action"] for c in stub.calls] == ["query", "final"]
                        for label, width, height in (("desktop",1420,940), ("mobile",390,844)):
                            await page.set_viewport_size({"width":width, "height":height})
                            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                            await page.screenshot(path=args.output_dir / f"r2102-{label}.png", full_page=True)
                        assert not errors, errors
                        assert sha256(db.read_bytes()).digest() == before
                        print(json.dumps({"completed":1,"unchanged":1,"paid_calls":0,"browser_errors":[]}))
                    finally:
                        await browser.close()
            finally:
                await asyncio.to_thread(server.shutdown)
                host.join()
    finally:
        await app.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chromium")
    parser.add_argument("--output-dir", type=Path, required=True)
    with TemporaryDirectory() as folder:
        asyncio.run(demo(Path(folder), parser.parse_args()))
