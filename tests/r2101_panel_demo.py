"""Actual local dashboard + scheduler + synthetic model; browser close/reopen demo.

Run: python tests/r2101_panel_demo.py --chromium /path/to/chromium --output-dir /tmp/r2101
Requires the same stub-safe Core environment as thinker_r203_demo, plus Playwright.
Only loopback HTTP is allowed; no real data, provider traffic, or paid requests.
"""
from __future__ import annotations

import argparse
import asyncio
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from standalone import LocalChat, LocalHTTPServer
from thinker_r203_demo import SETTINGS, PROJECT, QUESTION, CONCLUSION, UNKNOWN, Stub, fixture

SECOND = '第二个合成作业：加载方式何时调整？'


def fetch(server, name, params=''):
    req = Request(f'{server.origin}/astrbot_plugin_cyrene_memory/page/thinker_{name}{params}',
                  headers={'Authorization': 'Bearer ' + server.token})
    with urlopen(req, timeout=4) as response:
        return json.load(response)


async def wait_jobs(server, predicate, timeout=14):
    async with asyncio.timeout(timeout):
        while True:
            jobs = (await asyncio.to_thread(fetch, server, 'jobs'))['jobs']
            if predicate(jobs):
                return jobs
            await asyncio.sleep(.1)


async def run(directory, args):
    from playwright.async_api import async_playwright, expect
    settings = deepcopy(SETTINGS)
    settings['thinker']['scheduler'] = {'enabled': True, 'concurrency': 1, 'queue_limit': 8}
    app = LocalChat(directory, settings)
    stub = Stub()
    gate = asyncio.Event()
    entered = asyncio.Event()
    calls = 0

    async def respond(_model, messages, tools=None, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await asyncio.wait_for(gate.wait(), timeout=14)
        return await stub.respond(messages, tools=tools, **kwargs)

    try:
        assert app.thinker is not None
        path = directory / 'cyrene_memory.db'
        fixture(path)
        before = sha256(path.read_bytes()).hexdigest()
        # Patch the synthetic class, including copies used by per-job runners.
        model_type = type(app.context.models['default'])
        with patch.object(model_type, 'complete', new=respond), LocalHTTPServer(0, app) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                async with async_playwright() as pw:
                    options = {'args': ['--no-sandbox']}
                    if args.chromium:
                        options['executable_path'] = args.chromium
                    browser = await pw.chromium.launch(**options)
                    try:
                        context = await browser.new_context(viewport={'width': 1420, 'height': 940})
                        async def permit(route):
                            request_url = urlsplit(route.request.url)
                            if (request_url.scheme, request_url.netloc) == ('http', server.host):
                                await route.continue_()
                            else:
                                await route.abort()
                        await context.route('**/*', permit)
                        url = f'{server.origin}/dashboard#{server.token}'
                        errors = []
                        async def open_panel():
                            page = await context.new_page()
                            page.on('pageerror', lambda error: errors.append(str(error)))
                            await page.goto(url)
                            await page.locator('[data-tab="thinker"]').click()
                            await expect(page.get_by_text('调度器运行中', exact=False)).to_be_visible()
                            return page
                        page = await open_panel()
                        form = page.locator('#panel-thinker form')
                        await form.get_by_label('授权项目').select_option(PROJECT)
                        await form.get_by_label('思考问题').fill(QUESTION)
                        await form.get_by_role('button', name='加入后台作业').click()
                        await asyncio.wait_for(entered.wait(), timeout=6)
                        await form.get_by_label('思考问题').fill(SECOND)
                        await form.get_by_label('作业优先级').select_option('1')
                        await form.get_by_role('button', name='加入后台作业').click()
                        active = await wait_jobs(server, lambda jobs: sorted(j['status'] for j in jobs) == ['queued','running'])
                        assert len(active) == 2
                        region = page.locator('#panel-thinker article[aria-label="后台作业"]')
                        await expect(region.get_by_text('排队中', exact=False)).not_to_have_count(0)
                        await expect(region.get_by_text('执行中', exact=False)).not_to_have_count(0)
                        args.output_dir.mkdir(parents=True, exist_ok=True)
                        await page.screenshot(path=args.output_dir / 'r2101-queue-desktop.png', full_page=True)
                        # Explicit close, not just navigation; scheduler is server-owned.
                        await page.close()
                        gate.set()
                        complete = await wait_jobs(server, lambda jobs: len(jobs) == 2 and all(j['status'] == 'completed' for j in jobs))
                        assert calls == 4, (calls, stub.calls)
                        assert [call['action'] for call in stub.calls] == ['query','final','query','final']
                        page = await open_panel()
                        region = page.locator('#panel-thinker article[aria-label="后台作业"]')
                        await expect(region.get_by_text('已完成', exact=False)).not_to_have_count(0)
                        await region.get_by_role('button', name='查看关联思考档案').click()
                        await expect(page.get_by_text(CONCLUSION, exact=True)).to_be_visible()
                        await expect(page.get_by_text(UNKNOWN, exact=True)).to_be_visible()
                        await page.screenshot(path=args.output_dir / 'r2101-desktop.png', full_page=True)
                        await page.set_viewport_size({'width': 390, 'height': 844})
                        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                        await page.screenshot(path=args.output_dir / 'r2101-mobile.png', full_page=True)
                        assert not errors, errors
                        assert sha256(path.read_bytes()).hexdigest() == before
                        receipt = {'J01_browser_close': 'passed', 'two_tasks': [j['status'] for j in complete],
                                   'model_stub_calls': calls, 'paid_calls': 0, 'memory_unchanged': True,
                                   'desktop_mobile': 'captured from real local dashboard', 'browser_errors': errors}
                        (args.output_dir / 'r2101-panel-receipt.json').write_text(json.dumps(receipt, ensure_ascii=False, indent=2))
                        print(json.dumps(receipt, ensure_ascii=False))
                    finally:
                        gate.set()
                        await browser.close()
            finally:
                await asyncio.to_thread(server.shutdown)
                thread.join()
    finally:
        await app.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--chromium', default=os.getenv('CHROMIUM_EXECUTABLE'))
    args = parser.parse_args()
    with TemporaryDirectory(prefix='r2101-synthetic-panel-') as folder:
        asyncio.run(run(Path(folder), args))
