"""Browser-only, synthetic UI contract test.

Run: python tests/r203_panel_smoke.py
Requires Playwright + Chromium. All browser requests are intercepted locally;
no live memory service, model provider, or user data is used.
"""
import asyncio
import json
import os
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import async_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://127.0.0.1:9999"
BAD = '<img src="x" onerror="window.fixtureExecuted=true">'
RUN = "a" * 32

async def main():
    submissions = []
    cancel = []
    state = {"busy": False, "active_run_id": None}
    run = {
        "run_id": RUN, "question": "合成问题", "status": "running",
        "created_at": "2023-11-14T22:13:20Z", "model": "fixture",
        "scope_id": "modern", "usage_complete": False, "cost_complete": False,
        "known_usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
        "estimated_costs": {"CNY": "0.001"}, "sources": [],
        "retrieval_log": [{"round": 0, "query": {}, "matched": 1, "added": 1},
                          {"round": 1, "query": {"keyword": BAD}, "matched": 1, "added": 0}],
        "actual_scope": {"sources": ["event", "l2"], "since": 1700000000,
                         "until": 1700003600, "project": "p1"},
        "stop_reason": "no_new_evidence",
        "evidence": [{"ref": "event:1", "quote": BAD, "kind": "event"}],
    }
    async def reply(route):
        request = route.request
        path = urlparse(request.url).path
        if path == "/dashboard":
            html = (ROOT / "pages/dashboard/index.html").read_text()
            html = html.replace('<script type="module">', '<script src="/local-dashboard.js"></script><script type="module">', 1)
            return await route.fulfill(body=html, content_type="text/html")
        if path == "/local-dashboard.js":
            return await route.fulfill(body=(ROOT / "standalone_dashboard.js").read_text(),
                                       content_type="application/javascript")
        name = path.rsplit("/", 1)[-1]
        status = 200
        if name == "thinker_status":
            data = {"enabled": True, "model": "fixture", "scopes": ["modern","legacy"],
                    "system_prompt": "", "scope_options": {"modern": {
                        "sources": ["event","l2","task"], "projects": ["p1","p2"],
                        "since": 1700000000, "until": 1700003600}},
                    "limits": {"max_rounds":3, "max_items":30,"max_chars":12000}, **state}
        elif name == "thinker_runs":
            data = {"runs": [run] if len(submissions) >= 3 else [], "has_more": False}
        elif name == "thinker_result":
            data = run
        elif name == "thinker_submit":
            submissions.append(request.post_data_json)
            if len(submissions) < 3:
                data, status = {"error": "synthetic lost receipt"}, 503
            else:
                state.update(busy=True, active_run_id=RUN)
                data = {"run_id": RUN, "status": "accepted"}
        elif name == "thinker_cancel":
            cancel.append(request.post_data_json)
            run.update(status="cancelled", sources=[run["evidence"][0]])
            state.update(busy=False, active_run_id=None)
            data = {"run_id": RUN, "status": "cancelled"}
        elif name == "stats":
            data = {}
        else:
            data = {"items": []}
        await route.fulfill(status=status, body=json.dumps(data), content_type="application/json")

    async with async_playwright() as pw:
        options = {"args": ["--no-sandbox"]}
        if os.environ.get("CHROMIUM_EXECUTABLE"):
            options["executable_path"] = os.environ["CHROMIUM_EXECUTABLE"]
        browser = await pw.chromium.launch(**options)
        try:
            context = await browser.new_context(viewport={"width":1420,"height":940}, timezone_id="UTC")
            page = await context.new_page()
            await page.route("**/*", reply)
            await page.goto(ORIGIN + "/dashboard#fixture")
            await page.locator('[data-tab="thinker"]').click()
            form = page.locator("#panel-thinker form")
            source = form.get_by_role("group", name="来源")
            await expect(source.get_by_role("checkbox")).to_have_count(3)
            await expect(form.get_by_label("授权项目").locator("option")).to_have_count(3)
            await form.get_by_label("思考问题").fill("合成问题")
            start = form.get_by_role("button", name="开始思考")
            for label in ("原始事件", "L2 长期经历", "当前任务"):
                await source.get_by_label(label).uncheck()
            await expect(start).to_be_disabled()
            await source.get_by_label("原始事件").check()
            await source.get_by_label("L2 长期经历").check()
            await form.get_by_label("授权项目").select_option("p1")
            await form.get_by_label("起始时间").fill("2020-01-01T00:00:00")
            await expect(start).to_be_disabled()
            await form.get_by_label("起始时间").fill("2023-11-14T22:13:20")
            await expect(start).to_be_enabled()
            await start.click()
            await expect(form.get_by_text("未确认提交结果", exact=False)).to_be_visible()
            await start.click()
            await expect(form.get_by_text("未确认提交结果", exact=False)).to_be_visible()
            await source.get_by_label("当前任务").check()
            await start.click()
            await expect(form.get_by_role("button", name="停止思考")).to_be_enabled()
            assert len(submissions) == 3
            assert submissions[0]["request_id"] == submissions[1]["request_id"]
            assert submissions[2]["request_id"] != submissions[0]["request_id"]
            assert submissions[0]["filters"] == {"sources": ["event","l2"], "project": "p1", "since": 1700000000}
            assert submissions[2]["filters"]["sources"] == ["event","l2","task"]
            page.on("dialog", lambda dialog: dialog.accept())
            await form.get_by_role("button", name="停止思考").click()
            assert cancel == [{"run_id": RUN}]
            panel = page.locator("#panel-thinker")
            await expect(panel.get_by_text("检索过程", exact=True)).to_be_visible()
            await expect(panel.get_by_text("本次思考总用量", exact=True)).to_be_visible()
            await expect(panel.get_by_text("部分已知／总量未确认", exact=False)).to_be_visible()
            await panel.locator("details.evidence summary").click()
            await expect(panel.locator("blockquote")).to_have_text(BAD)
            assert not await page.evaluate("Boolean(window.fixtureExecuted)")
            await expect(panel.locator('img[src="x"]')).to_have_count(0)
            await form.get_by_label("材料范围").select_option("legacy")
            await expect(source).not_to_be_visible()
            await page.set_viewport_size({"width":390,"height":844})
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            print("PASS: narrowing, retry identity, cancel, trace, unknown totals, literal evidence, legacy/mobile")
        finally:
            await browser.close()

if __name__ == "__main__":
    asyncio.run(main())
