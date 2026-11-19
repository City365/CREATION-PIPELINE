"""Isolated browser regression; creates then soft-deletes only its own test tasks.

uv run --with playwright python Creation-Studio/tests/oneclick-workbench-browser.py
AI network responses are intercepted only in explicit mocked conversion checks.
"""
import asyncio
import json
import time
import traceback
import base64
import io
import zipfile
from pathlib import Path
from playwright.async_api import async_playwright

BASE = 'http://127.0.0.1:17821'
OUT = Path(__file__).resolve().parents[2] / 'outputs/workbench-validation'
CHROME = 'C:/Users/Mr.luo/AppData/Local/ms-playwright/chromium_headless_shell-1243/chrome-headless-shell-win64/chrome-headless-shell.exe'


async def main():
    OUT.mkdir(parents=True, exist_ok=True)
    results, tasks, errors = [], [], []
    async with async_playwright() as p:
        browser = await p.chromium.launch(executable_path=CHROME, headless=True)
        ctx = await browser.new_context(viewport={'width': 1600, 'height': 1000})
        page = await ctx.new_page()
        page.on('pageerror', lambda e: errors.append(str(e)))
        assert (await ctx.request.post(BASE + '/api/auth/login', data={'username': 'orange', 'password': 'orange'})).ok
        await page.goto(BASE + '/#oneclick')
        await page.locator('.ocv-task-switch select').wait_for(timeout=20000)
        pid = await page.locator('#oneclick-vue-host').get_attribute('data-project')
        headers = {'X-Project-Id': pid}

        async def api(path, method='get', data=None):
            response = await getattr(ctx.request, method)(BASE + '/api/agent/oneclick' + path,
                                                         headers=headers, **({'data': data} if data else {}))
            assert response.ok, (response.status, await response.text())
            return await response.json()

        async def check(name, fn):
            try:
                await fn()
                results.append({'name': name, 'status': 'passed'})
            except Exception as exc:
                results.append({'name': name, 'status': 'failed', 'error': traceback.format_exc()[-1600:]})
                await page.screenshot(path=str(OUT / f'failure-{len(results)}.png'))
            print(results[-1], flush=True)

        async def enter(cid, step='script', eid='EP001'):
            await page.goto(BASE + f'/#oneclick?creation={cid}&episode={eid}&step={step}')
            await page.wait_for_function("([cid,eid,step])=>{const h=document.querySelector('#oneclick-vue-host');const s=h?.querySelector('.ocv-task-switch select');return s?.value===cid&&h.querySelector('.ocv-episode-select select')?.value===eid&&location.hash.includes('step='+step)&&h.querySelector('[aria-current=step]')}", arg=[cid, eid, step])
            await page.wait_for_function("document.querySelector('.ocv')?.getAttribute('aria-busy')==='false'")

        async def pane(key, text):
            index = ['input', 'result', 'optimized'].index(key)
            box = page.locator('.ocv-editor-columns > section').nth(index)
            if not await box.locator('textarea').count():
                await box.get_by_role('button', name='编辑', exact=True).click()
            await box.locator('textarea').fill(text)

        async def value(key):
            box = page.locator('.ocv-editor-columns > section').nth(['input', 'result', 'optimized'].index(key))
            return await box.locator('textarea').input_value() if await box.locator('textarea').count() else await box.locator('article').inner_text()

        try:
            stamp = str(time.time_ns())
            for tag in ('甲', '乙'):
                item = await api('/projects', 'post', {'title': '回归测试' + tag + stamp,
                    'summary': '自动回归临时任务', 'mode': 'novel', 'chapterCount': 2,
                    'cover':'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=',
                    'parameters': {'taskPrefix': 'TEST' + tag},
                    'files': [{'name': 'novel.md', 'content': f'第一章 雨夜\n{tag}集原文\n第二章 来信\n{tag}第二集原文'}]})
                tasks.append(item['id'])
            cid = tasks[0]
            await page.reload()
            await enter(cid)

            async def routing():
                await page.locator('.ocv-flow-heading').filter(has_text='剧本转分镜').click()
                assert 'step=board' in page.url
                await page.reload()
                await page.locator('.ocv-shared-config').wait_for()
                assert 'step=board' in page.url
                assert '剧本转分镜' in await page.locator('[aria-current=step]').inner_text()
                await page.go_back()
                await page.wait_for_timeout(300)
                assert 'step=script' in page.url
            await check('步骤路由、刷新与后退', routing)

            async def edits():
                await enter(cid)
                await pane('input', '# 输入草稿')
                await pane('result', '# 剧本结果\n\n**对白**')
                await pane('optimized', '# 调整稿')
                await page.locator('#ocv-user-advice').fill('保留对白')
                await page.locator('.ocv-shared-config select').nth(1).select_option('script')
                await page.locator('.ocv-shared-config select').nth(2).select_option('review')
                await page.locator('.ocv-shared-config').get_by_role('button', name='保存', exact=True).click()
                await page.wait_for_function("document.querySelector('.ocv')?.getAttribute('aria-busy')==='false'")
                await page.reload()
                await page.locator('.ocv-editor-columns').wait_for()
                assert '剧本结果' in await value('result')
                assert '调整稿' in await value('optimized')
                assert await page.locator('#ocv-user-advice').input_value() == '保留对白'
                await page.locator('[aria-label=优化技能] option[value=review]').wait_for(state='attached')
                assert await page.locator('[aria-label=优化技能]').input_value() == 'review'
                assert await page.locator('.ocv-editor-columns').nth(0).locator('strong').count() > 0
            await check('三框编辑、Markdown、保存与配置持久化', edits)

            async def step_drafts():
                await enter(cid)
                await pane('result', '# 未保存草稿')
                await page.locator('.ocv-flow-heading').filter(has_text='剧本转分镜').click()
                await page.locator('.ocv-shared-config').get_by_role('button',name='读取上一步').click()
                assert '未保存草稿' in await page.locator('.ocv-board-source article').inner_text()
                await page.locator('.ocv-flow-heading').filter(has_text='小说转剧本').click()
                assert '未保存草稿' in await value('result')
                await page.locator('.ocv-episode-select select').select_option('EP002')
                await page.wait_for_function("document.querySelector('.ocv')?.getAttribute('aria-busy')==='false'")
                assert '第二集原文' in await value('input')
                assert not (await value('result')).strip()
                await page.locator('.ocv-episode-select select').select_option('EP001')
                await page.wait_for_function("document.querySelector('.ocv')?.getAttribute('aria-busy')==='false'")
                assert '未保存草稿' in await value('result')
            await check('步骤草稿、上游传递与分集隔离', step_drafts)

            async def task_drafts():
                await enter(cid)
                await pane('result', '# 任务甲草稿')
                await page.locator('.ocv-task-switch select').select_option(tasks[1])
                await page.wait_for_function("document.querySelector('.ocv')?.getAttribute('aria-busy')==='false'")
                assert not (await value('result')).strip()
                await page.locator('.ocv-task-switch select').select_option(cid)
                await page.wait_for_function("document.querySelector('.ocv')?.getAttribute('aria-busy')==='false'")
                assert '任务甲草稿' in await value('result')
                await page.reload()
                await page.locator('.ocv-editor-columns').wait_for()
                assert '任务甲草稿' not in await value('result')  # Explicit Save persists; unsaved cache is session-only.
            await check('任务切换、草稿隔离与刷新恢复已保存稿', task_drafts)

            async def conversions():
                await enter(cid)
                await pane('input', '# 原文')
                await page.locator('#ocv-user-advice').fill('建议甲')
                await page.locator('[aria-label=转化技能]').select_option('script')
                await page.locator('[aria-label=优化技能]').select_option('review')
                captured = []
                async def reply(route):
                    data = route.request.post_data_json
                    captured.append(data)
                    await route.fulfill(json={'content': '# 优化响应' if data['optimize'] else '# 转换响应'})
                await page.route('**/api/agent/oneclick/workflow/*/convert?*', reply)
                boxes = page.locator('.ocv-editor-columns > section')
                await boxes.nth(1).get_by_role('button', name='转换', exact=True).click()
                await page.wait_for_function("document.querySelector('.ocv')?.getAttribute('aria-busy')==='false'")
                assert '转换响应' in await value('result')
                await boxes.nth(2).get_by_role('button', name='转换', exact=True).click()
                await page.wait_for_function("document.querySelector('.ocv')?.getAttribute('aria-busy')==='false'")
                assert '优化响应' in await value('optimized')
                assert captured[0]['skill'] == 'script' and captured[1]['skill'] == 'review'
                assert all(x['advice'] == '建议甲' for x in captured)
                assert captured[1]['input'] == '# 转换响应'
                await boxes.nth(2).get_by_role('button', name='互换').click()
                assert '优化响应' in await value('result') and '转换响应' in await value('optimized')
                await page.unroute('**/api/agent/oneclick/workflow/*/convert?*')
            await check('两个独立转换、技能/建议参数与互换（模型响应模拟）', conversions)

            async def pending_conversion():
                await enter(cid)
                await pane('input', '输入')
                async def delayed(route):
                    await asyncio.sleep(.6)
                    await route.fulfill(json={'content': '# 延迟剧本响应'})
                await page.route('**/api/agent/oneclick/workflow/*/convert?*', delayed)
                await page.locator('.ocv-editor-columns > section').nth(1).get_by_role('button', name='转换', exact=True).click()
                heading = page.locator('.ocv-flow-heading').filter(has_text='剧本转分镜')
                assert await heading.is_disabled(), '转换期间仍可切换阶段，响应可能写入错误步骤'
                await page.wait_for_timeout(800)
                await page.unroute('**/api/agent/oneclick/workflow/*/convert?*')
            await check('转换期间步骤与返回结果隔离', pending_conversion)

            async def failures():
                await enter(cid)
                await pane('input', '失败重试输入')
                await pane('result', '# 保留现有稿')
                async def unavailable(route):
                    await route.fulfill(status=502, json={'detail': '测试上游服务不可用'})
                await page.route('**/api/agent/oneclick/workflow/*/convert?*', unavailable)
                button = page.locator('.ocv-editor-columns > section').nth(1).get_by_role('button', name='转换', exact=True)
                await button.click()
                await page.get_by_role('alert').filter(has_text='测试上游服务不可用').wait_for()
                assert '保留现有稿' in await value('result') and await button.is_enabled()
                await page.unroute('**/api/agent/oneclick/workflow/*/convert?*')
                async def conflict(route):
                    await route.fulfill(status=409, json={'detail': '记录已更新，请重新打开该集'})
                await page.route('**/api/agent/oneclick/workflow/EP001?*', conflict)
                await page.locator('.ocv-shared-config').get_by_role('button', name='保存', exact=True).click()
                await page.get_by_role('alert').filter(has_text='记录已更新').wait_for()
                assert '保留现有稿' in await value('result')
                await page.unroute('**/api/agent/oneclick/workflow/EP001?*')
                async def fail_workspace(route):
                    await route.fulfill(status=503, json={'detail': '测试任务加载失败'})
                await page.route('**/api/agent/oneclick/workspace?*', fail_workspace)
                await page.locator('.ocv-task-switch select').select_option(tasks[1])
                await page.get_by_role('alert').filter(has_text='测试任务加载失败').wait_for()
                assert await page.locator('.ocv-task-switch select').input_value() == cid
                assert '保留现有稿' in await value('result')
                await page.unroute('**/api/agent/oneclick/workspace?*')
            await check('转换失败、保存冲突与任务加载失败保留原稿', failures)

            async def empty_progress():
                await enter(cid)
                await pane('result', '')
                await page.locator('.ocv-shared-config').get_by_role('button', name='保存', exact=True).click()
                await page.wait_for_function("document.querySelector('.ocv')?.getAttribute('aria-busy')==='false'")
                assert '0/1' in await page.locator('.ocv-flow-heading').filter(has_text='小说转剧本').inner_text()
            await check('保存空结果不会错误标记阶段完成', empty_progress)

            async def json_page():
                url = '/workflow/EP001?creation=' + cid
                workflow = await api(url)
                block = chr(10).join(['_::~OUTPUT_START::~_', '时长：12秒',
                                      'SHOT 1: 在车站收到旧信。', '_::~OUTPUT_END::~_'])
                await api(url, 'put', {'stage': 'prompts', 'version': workflow['version'],
                                       'values': {'result': block}})
                await enter(cid, 'json')
                await page.reload()
                await page.get_by_role('button', name='按技能 6 整理').click()
                await page.get_by_role('navigation', name='分镜组别').get_by_role('button', name='G01', exact=True).wait_for()
                async def asset_list(route):
                    await route.fulfill(json={'ok': True, 'data': {'root': 'D:/assets', 'files': [
                        {'name': '站台.png', 'media': 'image', 'rel': '素材/场景/站台.png', 'url': '/missing-test-image.png'},
                        {'name': '街道.png', 'media': 'image', 'rel': '素材/场景/街道.png', 'url': '/missing-test-image.png'},
                    ]}})
                assets_route = '**/api/assets/dir?*'
                await page.route(assets_route, asset_list)
                await page.get_by_role('button', name='添加图片').click()
                await page.get_by_role('dialog', name='从项目素材库选择图片').get_by_role('button', name='站台.png').click()
                await page.unroute(assets_route, asset_list)
                await page.get_by_label('前置提示词（风格）').fill('验收风格')
                await page.get_by_role('button', name='查看 JSON').click()
                assert '验收风格' in await page.get_by_label('参数 JSON').input_value()
                await page.get_by_role('button', name='保存参数').click()
                await page.get_by_text('已保存', exact=True).wait_for()
                saved = await api(url)
                assert json.loads(saved['documents']['json'])['items'][0]['images'][0]['path'] == 'D:/assets/素材/场景/站台.png'
                await page.get_by_role('button', name='参考生视频').click()
                await page.get_by_role('button', name='详情', exact=True).click()
                detail = page.locator('dialog.ocv-batch-task-dialog')
                await detail.get_by_role('heading', name='视频提示词').wait_for()
                await detail.get_by_role('heading', name='成片').wait_for()
                await detail.get_by_role('button', name='编辑提示词', exact=True).click()
                await page.route(assets_route, asset_list)
                picker = page.get_by_role('dialog', name='从项目素材库选择图片')
                await detail.get_by_role('button', name='替换图 1', exact=True).click()
                await picker.get_by_role('button', name='街道.png').click()
                await detail.get_by_role('button', name='添加图片').click()
                await picker.get_by_role('button', name='站台.png').click()
                await detail.get_by_role('button', name='删除图 2', exact=True).click()
                assert '街道.png' in await detail.locator('figcaption').inner_text()
                await page.unroute(assets_route, asset_list)
                await page.get_by_label('分镜名称').fill('镜头验收')
                await page.get_by_role('button', name='仅保存').click()
                await page.get_by_role('heading', name='镜头验收', exact=True).wait_for()
                await page.reload()
                await page.get_by_role('heading', name='镜头验收', exact=True).wait_for()
                saved = await api(url)
                images = json.loads(saved['documents']['json'])['items'][0]['images']
                assert [image['path'] for image in images] == ['D:/assets/素材/场景/街道.png']
                await page.get_by_role('button', name='查看任务参数').click()
                assert await page.get_by_label('前置提示词（风格）').input_value() == '验收风格'
            await check('技能6整理、逐镜表单与数据库刷新恢复', json_page)

            async def generation_submit():
                from urllib.parse import urlsplit, parse_qs

                url = '/workflow/EP001?creation=' + cid
                current = await api(url)
                batch = json.loads(current['documents']['json'])
                batch['items'].append({**batch['items'][0], 'title': '生成入口验收'})
                await api(url, 'put', {'stage': 'json', 'version': current['version'],
                                       'values': {'result': json.dumps(batch, ensure_ascii=False)}})
                submissions, queued, task_rows, actions = [], [], {}, []
                pattern = '**/api/**'

                async def fake_tasks(route):
                    request = route.request
                    parsed = urlsplit(request.url)
                    path = parsed.path
                    async def reply(data):
                        await route.fulfill(json={'ok': True, 'data': data})
                    if path == '/api/state':
                        response = await route.fetch()
                        state_data = await response.json()
                        state_data['data']['channels']['video'] = [{'id':'mock-channel','enabled':True,'active':True}]
                        state_data['data']['workflows'] = [{'id':'mock-workflow','channelId':'mock-channel'}]
                        await route.fulfill(response=response,json=state_data)
                        return
                    if path == '/api/events' and request.method == 'POST':
                        body = request.post_data_json
                        assert body['pendingSchedule'] is True
                        submissions.append(body)
                        event_id = f'mock-event-{len(submissions)}'
                        task_rows[event_id] = {'id':event_id,'status':'unscheduled','items':[{'id':event_id+'-item','status':'queued'}]}
                        await reply(task_rows[event_id])
                    elif path.startswith('/api/events/mock-event-'):
                        event_id = path.split('/')[3]
                        row = task_rows[event_id]
                        if path.endswith('/queue'):
                            saved=await api(url)
                            assert any((item.get('generation') or {}).get('eventId')==event_id
                                       for item in json.loads(saved['documents']['json'])['items'])
                            queued.append(event_id)
                            row['status']='completed'
                            row['items'][0].update(status='success',refId=event_id+'-job')
                        elif path.endswith('/retry') and request.method == 'POST':
                            actions.append(('retry',event_id))
                        elif request.method == 'DELETE' and '/items/' in path:
                            actions.append(('delete',event_id))
                            row['items']=[]
                        await reply(row)
                    elif path == '/api/jobs' and 'eventId=mock-event-' in parsed.query:
                        event_id=parse_qs(parsed.query)['eventId'][0]
                        await reply({'jobs':[{'id':event_id+'-job','outputs':[{'type':'video','path':'mock-video.mp4'}]}]})
                    elif path == '/api/file' and 'mock-video.mp4' in parsed.query:
                        await route.fulfill(status=404)
                    elif path.startswith('/api/tasks/mock-event-') and path.endswith('/probe'):
                        await reply({'mock': True})
                    elif request.method != 'GET' and (path.startswith('/api/events') or path.startswith('/api/jobs')):
                        await route.abort()
                        raise AssertionError(f'Unexpected generation endpoint {path}')
                    else:
                        await route.continue_()

                await page.route(pattern, fake_tasks)
                try:
                    await enter(cid, 'generation')
                    await page.locator('.evt-shot-card').first.wait_for()
                    await page.reload()
                    await page.locator('.evt-shot-card').first.wait_for()
                    cards=page.locator('.evt-shot-card')
                    await cards.first.get_by_role('button',name='生成',exact=True).click()
                    await cards.first.get_by_role('button',name='重新生成').wait_for()
                    await cards.first.get_by_role('button',name='删除').wait_for()
                    await cards.first.get_by_role('button',name='探针').click()
                    probe=page.get_by_role('dialog',name='探针结果')
                    await probe.get_by_text('"mock": true',exact=False).wait_for()
                    await probe.get_by_role('button',name='关闭').click()
                    await cards.nth(1).get_by_role('button',name='编辑',exact=True).click()
                    await page.get_by_label('视频提示词',exact=True).fill('保存后提交验收')
                    await page.get_by_role('button',name='保存并生成').click()
                    await cards.nth(1).get_by_role('button',name='重新生成').wait_for()
                    assert len(queued)==len(submissions)==2
                    assert submissions[1]['items'][0]['prompt']=='保存后提交验收'
                    await page.reload()
                    await cards.nth(1).get_by_role('button',name='重新生成').wait_for()
                    assert await cards.nth(1).locator('video').count()==1
                    page.on('dialog', lambda confirm: confirm.accept())
                    await cards.first.get_by_role('button',name='重新生成').click()
                    await cards.first.get_by_role('button',name='删除').click()
                    await cards.first.get_by_text('已移除',exact=True).wait_for()
                    assert actions==[('retry','mock-event-1'),('delete','mock-event-1')]
                finally:
                    await page.unroute(pattern,fake_tasks)
            await check('单组提交、保存并生成、任务关联与成片回读（拦截提交）', generation_submit)


            async def task_management():
                await page.goto(BASE + f'/#oneclick?section=taskmanage&creation={cid}')
                await page.locator('.ocv-small-episodes').wait_for()
                await page.get_by_role('searchbox', name='搜索任务').fill('回归测试甲' + stamp)
                assert await page.locator('.ocv-hub-tasks > button').count() == 1
                await page.get_by_label('任务状态', exact=True).select_option('ready')
                assert await page.locator('.ocv-hub-tasks > button').count() == 0
                await page.get_by_label('任务状态', exact=True).select_option('all')
                await page.get_by_label('任务排序', exact=True).select_option('name')
                assert await page.locator('.ocv-hub-tasks > button').count() == 1
                await page.get_by_role('searchbox', name='搜索剧集').fill('第二')
                assert await page.locator('.ocv-small-episodes > button:not(.ocv-add-episode)').count() == 1
                await page.get_by_role('searchbox', name='搜索剧集').fill('')
                await page.get_by_role('button', name='＋ 新建集').click()
                dialog = page.get_by_role('dialog', name='新建集', exact=True)
                await dialog.get_by_label('集名称').fill('新增测试集')
                await dialog.get_by_label('小说原文').fill('新增集原文')
                await dialog.get_by_role('button', name='创建', exact=True).click()
                await dialog.wait_for(state='hidden')
                await page.get_by_role('button', name='第3集 新增测试集').click()
                await page.locator('.ocv-editor-columns').wait_for()
                assert '新增集原文' in await value('input')
                assert 'episode=EP003' in page.url
                await page.goto(BASE + f'/#oneclick?section=taskmanage&creation={cid}')
                item = page.locator('.ocv-hub-tasks > button').filter(has_text='回归测试甲' + stamp)
                await item.click(button='right')
                await page.get_by_role('menuitem', name='详情').click()
                assert cid in await page.get_by_role('dialog', name='任务详情').inner_text()
                await page.get_by_role('button', name='关闭详情', exact=True).click()
                await item.click(button='right')
                await page.get_by_role('menuitem', name='重命名').click()
                rename = page.get_by_role('dialog', name='重命名任务')
                await rename.get_by_label('名称').fill('改名甲' + stamp)
                await rename.get_by_role('button', name='确认').click()
                await rename.wait_for(state='hidden')
                await page.get_by_role('searchbox', name='搜索任务').fill('改名甲' + stamp)
                item = page.locator('.ocv-hub-tasks > button').filter(has_text='改名甲' + stamp)
                await item.click(button='right')
                await page.get_by_role('menuitem', name='编辑', exact=True).click()
                edit = page.get_by_role('dialog', name='编辑任务')
                await edit.get_by_label('简介', exact=True).fill('修改后的简介')
                await edit.get_by_role('button', name='保存', exact=True).click()
                await edit.wait_for(state='hidden')
                updated = (await api('/projects'))['items']
                assert next(x for x in updated if x['id'] == cid)['summary'] == '修改后的简介'
            await check('任务/剧集检索、新建集、详情、重命名与编辑', task_management)

            async def new_task():
                await page.goto(BASE + f'/#oneclick?section=taskmanage&creation={cid}')
                await page.get_by_role('button', name='新建任务', exact=True).click()
                drawer = page.get_by_role('dialog', name='新建任务', exact=True)
                assert await drawer.get_by_role('button', name='创建任务', exact=True).is_disabled()
                await drawer.get_by_role('button', name='灵感模式').click()
                assert await drawer.get_by_label('灵感与想法').count() == 1
                await drawer.get_by_role('button', name='小说模式').click()
                assert await drawer.get_by_label('灵感与想法').count() == 0
                await drawer.get_by_label('项目名称').fill('UI创建' + stamp)
                await drawer.get_by_label('简介', exact=True).fill('界面创建测试')
                await drawer.get_by_label('章节数量').fill('2')
                png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=')
                await drawer.locator('input[type=file][accept*="image/png"]').set_input_files({'name':'cover.png','mimeType':'image/png','buffer':png})
                raw = io.BytesIO()
                with zipfile.ZipFile(raw, 'w') as z:
                    z.writestr('chapter1.txt', '第一章 UI甲\n正文甲')
                    z.writestr('chapter2.md', '第二章 UI乙\n正文乙')
                await drawer.locator('#ocv-create-files').set_input_files({'name':'chapters.zip','mimeType':'application/zip','buffer':raw.getvalue()})
                await drawer.locator('.ocv-uploaded-files > div').nth(1).wait_for()
                await drawer.get_by_role('button', name='创建任务', exact=True).click()
                await drawer.wait_for(state='hidden')
                created = next(x for x in (await api('/projects'))['items'] if x['title'] == 'UI创建' + stamp)
                tasks.append(created['id'])
                assert created['episodeCount'] == 2
                # Delete only the newly created test task through the actual menu.
                await page.get_by_role('searchbox', name='搜索任务').fill('UI创建' + stamp)
                item = page.locator('.ocv-hub-tasks > button').filter(has_text='UI创建' + stamp)
                await item.click(button='right')
                await page.get_by_role('menuitem', name='删除', exact=True).click()
                await page.get_by_role('dialog', name='删除任务').get_by_role('button', name='确认').click()
                await page.get_by_role('dialog', name='删除任务').wait_for(state='hidden')
                tasks.remove(created['id'])
                assert not any(x['id'] == created['id'] for x in (await api('/projects'))['items'])
            await check('侧滑新建、模式限制、封面/ZIP上传、分集与删除', new_task)

            async def responsive():
                await enter(cid)
                for width in (1920, 1440, 1280):
                    await page.set_viewport_size({'width': width, 'height': 900})
                    boxes = await page.locator('.ocv-editor-columns > section').evaluate_all('(es)=>es.map(e=>{const r=e.getBoundingClientRect();return {width:r.width,right:r.right}})')
                    assert len(boxes) == 3 and all(b['width'] > 100 and b['right'] <= width + 1 for b in boxes), (width, boxes)
                await page.set_viewport_size({'width':1600,'height':1000})
                await page.screenshot(path=str(OUT / 'workbench-after.png'))
            await check('桌面宽度下三框完整显示', responsive)
            results.append({'name': '浏览器运行错误', 'status': 'failed' if errors else 'passed', 'errors': errors})
        finally:
            for cid in tasks:
                await api('/projects/' + cid, 'delete')
            await browser.close()
            (OUT / 'browser-results.json').write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')
    if any(x['status'] == 'failed' for x in results):
        raise SystemExit(1)


if __name__ == '__main__':
    asyncio.run(main())
