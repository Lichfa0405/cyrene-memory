"""Synthetic browser contract test for the incremental background-job controls.

Run with Playwright + Chromium: python tests/r2101_panel_smoke.py
All network requests are intercepted. This is UI testing, not a backend claim.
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
JOB, RUN, REVIEW = "b" * 32, "c" * 32, "d" * 32


async def main():
    jobs = [{"job_id": REVIEW, "question": BAD, "status": "review", "attempt_no": 2,
             "run_id": RUN, "priority": 0, "created_at": "2026-01-01T00:00:00Z",
             "result": {"elapsed_ms": 1400, "usage": {"total_tokens": 41},
                        "estimated_cost_total": {"amount": "0.001", "currency": "CNY"},
                        "error": BAD}}]
    submissions, mutations = [], []
    synthetic_run = {"run_id": RUN, "question": "合成档案", "status": "completed",
                     "scope_id": "test", "model": "fixture", "conclusion": "合成结果",
                     "created_at": "2026-01-01T00:00:00Z"}

    async def reply(route):
        request = route.request
        path = urlparse(request.url).path
        if path == '/dashboard':
            html = (ROOT / 'pages/dashboard/index.html').read_text()
            html = html.replace('<script type="module">', '<script src="/local-dashboard.js"></script><script type="module">', 1)
            return await route.fulfill(body=html, content_type='text/html')
        if path == '/local-dashboard.js':
            return await route.fulfill(body=(ROOT / 'standalone_dashboard.js').read_text(), content_type='application/javascript')
        name = path.rsplit('/', 1)[-1]
        if name.startswith('thinker_job'):
            name = name.removeprefix('thinker_')
        status = 200
        if name == 'thinker_status':
            data = {"enabled": True, "jobs_enabled": True, "model": "fixture", "scopes": ["test"], "system_prompt": "", "busy": False}
        elif name == 'job_status':
            data = {"enabled": True, "scheduler": {"running": True, "healthy": True}, "concurrency": 1, "queue_limit": 10,
                    "counts": {"queued": sum(j['status'] == 'queued' for j in jobs), "running": 0}}
        elif name == 'jobs':
            data = {"jobs": jobs, "page": 1, "has_more": False}
        elif name == 'job_detail':
            from urllib.parse import parse_qs
            key = parse_qs(urlparse(request.url).query)['job_id'][0]
            data = next(job for job in jobs if job['job_id'] == key)
        elif name == 'job_submit':
            submissions.append(request.post_data_json)
            if len(submissions) == 1:
                data, status = {"error": "receipt lost"}, 503
            else:
                data = {"job_id": JOB, "status": "queued", "question": submissions[-1]['question'], "created_at": "2026-01-01T00:01:00Z", "attempt_no": 0, "priority": submissions[-1]['priority']}
                jobs.insert(0, data)
        elif name in ('job_cancel', 'job_expedite', 'job_resume'):
            body = request.post_data_json
            mutations.append((name, body))
            data = next(job for job in jobs if job['job_id'] == body['job_id'])
            if name == 'job_cancel':
                data['status'] = 'cancelled'
            elif name == 'job_expedite':
                data['priority'] = 1
            else:
                data['status'] = 'queued'
        elif name == 'thinker_runs':
            data = {"runs": [synthetic_run], "has_more": False}
        elif name == 'thinker_result':
            data = synthetic_run
        else:
            data = {"items": []}
        await route.fulfill(status=status, body=json.dumps(data), content_type='application/json')

    async with async_playwright() as pw:
        options = {"args": ["--no-sandbox"]}
        if os.getenv('CHROMIUM_EXECUTABLE'):
            options['executable_path'] = os.environ['CHROMIUM_EXECUTABLE']
        browser = await pw.chromium.launch(**options)
        try:
            context = await browser.new_context(viewport={"width": 1420, "height": 940})
            await context.route('**/*', reply)
            page = await context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.on('dialog', lambda dialog: dialog.accept())
            await page.goto(ORIGIN + '/dashboard#fixture')
            await page.locator('[data-tab="thinker"]').click()
            region = page.locator('#panel-thinker article[aria-label="后台作业"]')
            await expect(region.get_by_text('调度器运行中', exact=False)).to_be_visible()
            await expect(region.get_by_text(BAD, exact=True)).to_have_count(3)  # list, question, error
            await expect(region.get_by_text('估算费用 0.001 CNY', exact=False)).to_be_visible()
            assert not await page.evaluate('Boolean(window.fixtureExecuted)')
            await expect(region.locator('img[src="x"]')).to_have_count(0)
            await region.get_by_role('button', name='确认恢复执行').click()
            await expect(region.get_by_text('排队中', exact=False)).not_to_have_count(0)
            assert mutations == [('job_resume', {'job_id': REVIEW, 'expected_attempt': 2, 'confirmed': True})]
            form = page.locator('#panel-thinker form')
            await form.get_by_label('思考问题').fill('合成新作业')
            submit = form.get_by_role('button', name='加入后台作业')
            await submit.click()
            await expect(form.get_by_text('未确认提交结果', exact=False)).to_be_visible()
            await submit.click()
            await expect(form.get_by_text('已加入后台作业', exact=False)).to_be_visible()
            assert submissions[0] == submissions[1]
            await expect(region.get_by_text('合成新作业', exact=True)).not_to_have_count(0)
            await region.get_by_role('button', name='人工加急').click()
            await expect(region.get_by_text('人工加急', exact=False)).not_to_have_count(0)
            assert mutations[-1] == ('job_expedite', {'job_id': JOB})
            await region.get_by_role('button', name='取消作业').click()
            await expect(region.get_by_text('已取消', exact=False)).not_to_have_count(0)
            assert mutations[-1] == ('job_cancel', {'job_id': JOB})
            await page.set_viewport_size({'width': 390, 'height': 844})
            assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            await page.close()
            assert len(mutations) == 3  # closing view sends no cancel
            page = await context.new_page()
            await page.goto(ORIGIN + '/dashboard#fixture')
            await page.locator('[data-tab="thinker"]').click()
            await expect(page.locator('#panel-thinker').get_by_text('已取消', exact=False)).not_to_have_count(0)
            assert not errors, errors
            print('PASS: scheduler UI, review confirmation/attempt, retry identity, expedite/cancel, escaped content, close/reopen, mobile')
        finally:
            await browser.close()


if __name__ == '__main__':
    asyncio.run(main())
