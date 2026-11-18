"""Explicit real-model smoke test. Requires --run; uses and removes a temporary task."""
import argparse
import asyncio
import json
from pathlib import Path
import time
from playwright.async_api import async_playwright


async def main():
    async with async_playwright() as p:
        req = await p.request.new_context(base_url='http://127.0.0.1:17821', timeout=180000)
        assert (await req.post('/api/auth/login', data={'username': 'orange', 'password': 'orange'})).ok
        headers = {'X-Project-Id': 'proj-b1a9643a02'}
        root, cid, results = '/api/agent/oneclick', None, []
        try:
            response = await req.post(root + '/projects', headers=headers, data={
                'title': '真实模型回归-' + str(time.time_ns()), 'mode': 'novel', 'files': [
                    {'name': 'test.md', 'content': '第一章 来信\n小林在车站收到旧信。他说：“去找寄信的人。”小夏点头。'}]})
            assert response.ok
            cid = (await response.json())['id']
            source = '小林在车站收到旧信。他说：“去找寄信的人。”小夏点头。'
            for stage, skill, optimize in [('script', 'script', False), ('script', 'review', True),
                                          ('board', 'storyboard', False), ('prompts', 'prompt', False)]:
                started = time.perf_counter()
                url = root + '/workflow/EP001?creation=' + cid
                response = await req.post(root + '/workflow/EP001/convert?creation=' + cid,
                    headers=headers, data={'stage': stage, 'model': '', 'skill': skill, 'input': source,
                        'advice': '这是回归小样。仅一个场景或镜头，总共120字以内，不要解释。', 'optimize': optimize})
                body = await response.json()
                item = {'stage': stage, 'skill': skill, 'optimize': optimize, 'model': 'system-default',
                        'status': response.status, 'seconds': round(time.perf_counter() - started, 2),
                        'characters': len(body.get('content', ''))}
                results.append(item)
                print(item, flush=True)
                assert response.ok and body.get('content', '').strip(), body
                source = body['content']
                workflow = await (await req.get(url, headers=headers)).json()
                saved = await req.put(url, headers=headers, data={'stage': stage,
                    'values': {'input': '回归输入', 'result': source}, 'version': workflow['version']})
                assert saved.ok
        finally:
            if cid:
                await req.delete(root + '/projects/' + cid, headers=headers)
            out = Path(__file__).resolve().parents[2] / 'outputs/workbench-validation'
            out.mkdir(parents=True, exist_ok=True)
            (out / 'real-default-model-results.json').write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')
            await req.dispose()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', action='store_true')
    if not parser.parse_args().run:
        parser.error('Pass --run explicitly to make real model calls')
    asyncio.run(main())
