import pytest
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
from app import oneclick_sql as sql


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setattr(sql.project_files, 'project_root', lambda _: tmp_path)
    def project(x_project_id: str = Header(...)):
        if x_project_id != 'test':
            raise HTTPException(403)
        return 'test'
    app = FastAPI()
    app.include_router(sql.router_for(project))
    client = TestClient(app, headers={'X-Project-Id': 'test'})
    response = client.post('/agent/oneclick/projects', json={
        'title': '回归专用', 'mode': 'novel', 'files': [
            {'name': 'novel.md', 'content': '第一章 雨夜\n原文甲\n第二章 来信\n原文乙'}]})
    return client, response.json()['id']


def test_novel_preface_does_not_become_extra_episode():
    parts = sql.split_text('# 雨城来信\n简介\n第一章 雨夜\n正文甲\n第二章 来信\n正文乙')
    assert len(parts) == 2
    assert '简介' in ''.join(parts)  # Preserve source rather than discard the preface.


@pytest.mark.parametrize('field,value', [('input', {}), ('optimized', 17), ('advice', []), ('model', {})])
def test_workflow_rejects_non_text_fields(desk, field, value):
    c, cid = desk
    url = '/agent/oneclick/workflow/EP001?creation=' + cid
    old = c.get(url).json()
    r = c.put(url, json={'stage': 'script', 'version': old['version'],
                          'values': {'result': '# 剧本', field: value}})
    assert r.status_code == 422
    assert c.get(url).json() == old


def test_json_save_rejects_invalid_json(desk):
    c, cid = desk
    url = '/agent/oneclick/workflow/EP001?creation=' + cid
    old = c.get(url).json()
    assert c.put(url, json={'stage': 'json', 'version': old['version'],
                            'values': {'result': '{broken'}}).status_code == 422


def test_repeated_episode_document_rejected(desk):
    c, _ = desk
    r = c.post('/agent/oneclick/projects', json={'title': '重复文档', 'mode': 'script', 'files': [
        {'name': 'a/EP001/剧本.md', 'content': '原稿'},
        {'name': 'b/EP001/剧本.md', 'content': '另一稿'}]})
    assert r.status_code == 422


def test_blank_conversion_does_not_call_model(desk, monkeypatch):
    c, cid = desk
    from app.models import factory
    def forbidden(*args, **kwargs):
        raise AssertionError('Blank input must not reach the model')
    monkeypatch.setattr(factory, 'create_chat_model', forbidden)
    assert c.post('/agent/oneclick/workflow/EP001/convert?creation=' + cid,
                  json={'stage': 'script', 'input': '  '}).status_code == 422


def test_conversion_model_advice_skill_and_optimization(desk, monkeypatch):
    c, cid = desk
    from app.models import factory
    from app import skills, main
    calls = []
    class Model:
        async def ainvoke(self, messages):
            calls.append(messages)
            return type('Reply', (), {'content': [{'type': 'text', 'text': '# 输出'}]})()
    monkeypatch.setattr(factory, 'create_chat_model', lambda selection: Model() if selection == 'chosen:model' else None)
    monkeypatch.setattr(skills, 'look', lambda project, key: {'topic': key, 'name': key})
    monkeypatch.setattr(main, 'skill_material', lambda project, topic, name: ('技能正文:' + topic, True))
    for optimize, skill in [(False, 'convert-skill'), (True, 'optimize-skill')]:
        r = c.post('/agent/oneclick/workflow/EP001/convert?creation=' + cid, json={
            'stage': 'script', 'input': '材料', 'advice': '保留对白',
            'model': 'chosen:model', 'skill': skill, 'optimize': optimize})
        assert r.status_code == 200, r.text
        assert r.json()['content'] == '# 输出'
        assert skill in calls[-1][0]['content']
        assert '保留对白' in calls[-1][1]['content']
        assert ('调整已有结果' in calls[-1][1]['content']) == optimize


def test_episode_numeric_sorting(desk):
    c, cid = desk
    with sql.database('test') as db:
        for eid in ('EP999', 'EP1000'):
            db.execute('INSERT INTO production_episodes VALUES(?,?,?,?)', (cid, eid, eid, ''))
    episodes = c.get('/agent/oneclick?creation=' + cid).json()['series']['episodes']
    assert [e['id'] for e in episodes] == ['EP001', 'EP002', 'EP999', 'EP1000']


def test_empty_upload_and_preserved_heading(desk):
    c, _ = desk
    assert c.post('/agent/oneclick/projects', json={'title': '空文件', 'mode': 'novel',
        'files': [{'name': 'empty.md', 'content': '   '}]}).status_code == 422
    body = {'title': '带简介', 'mode': 'novel', 'files': [{'name': 'novel.md',
        'content': '# 书名\n简介\n第一章 雨夜\n内容\n第二章 来信\n内容'}]}
    r = c.post('/agent/oneclick/projects', json=body)
    assert r.status_code == 200
    assert r.json()['series']['episodes'][0]['title'] == '第一章 雨夜'


def test_new_episode_updates_task_recency(desk):
    c, cid = desk
    before = c.get('/agent/oneclick/projects').json()['items'][0]['updatedAt']
    assert c.post('/agent/oneclick/episodes?creation=' + cid,
                  json={'title': '新增集', 'source': '小说'}).status_code == 200
    after = c.get('/agent/oneclick/projects').json()['items'][0]['updatedAt']
    assert after > before


@pytest.mark.parametrize('kind,status', [('empty', 502), ('auth', 502), ('rate', 429), ('timeout', 504), ('invalid', 422)])
def test_model_errors_are_safe_and_actionable(desk, monkeypatch, kind, status):
    c, cid = desk
    from app.models import factory
    class Model:
        async def ainvoke(self, _):
            if kind == 'empty':
                return type('Reply', (), {'content': ''})()
            if kind == 'invalid':
                raise ValueError('secret-value')
            if kind == 'timeout':
                raise TimeoutError('secret-value')
            error = RuntimeError('secret-value')
            error.status_code = 401 if kind == 'auth' else 429
            raise error
    monkeypatch.setattr(factory, 'create_chat_model', lambda _: Model())
    r = c.post('/agent/oneclick/workflow/EP001/convert?creation=' + cid,
               json={'stage': 'script', 'input': '输入'})
    assert r.status_code == status
    assert 'secret-value' not in r.text


def test_conversion_stream_uses_agent_session_and_selected_skill(desk, monkeypatch):
    import json
    from fastapi.responses import StreamingResponse
    from app import main, skills

    sessions = {}
    monkeypatch.setattr(main.store, 'save', lambda project, session: sessions.update({session['id']: session}))
    monkeypatch.setattr(skills, 'look', lambda *_: {'name': '调整技能', 'topic': 'review', 'source': 'builtin'})
    monkeypatch.setattr(main, 'skill_material', lambda *_: ('正文', True))

    async def execute(req, project, authorization, picks):
        assert req.session_id in sessions
        assert req.model_id == 'chosen:model'
        assert req.permission == 'readonly'
        from app.harness.policy import profile
        assert profile(req)['name'] == 'skill-delivery'
        assert picks[0]['topic'] == 'review'
        assert all(text in req.text for text in ('测试原文', '保留对白', '调整已有结果'))

        async def stream():
            for data in ({'type': 'delta', 'text': '草稿'},
                         {'type': 'replace', 'text': '正式稿'},
                         {'type': 'delta', 'text': '第二段'}, {'type': 'done'}):
                yield 'data: ' + json.dumps(data) + chr(10)*2
        return StreamingResponse(stream())

    monkeypatch.setattr(main, 'execute_chat', execute)
    client, cid = desk
    response = client.post('/agent/oneclick/workflow/EP001/convert?stream=true&creation=' + cid,
                           json={'stage': 'script', 'input': '测试原文', 'advice': '保留对白',
                                 'model': 'chosen:model', 'skill': 'review', 'optimize': True})
    assert [json.loads(line) for line in response.text.splitlines()] == [
        {'delta': '草稿'}, {'replace': '正式稿'}, {'delta': '第二段'}, {'done': True}]


def test_batch_keeps_groups_separated_by_blank_lines(tmp_path):
    from app.oneclick_sql import build_batch

    blocks = [
        chr(10).join(['_::~OUTPUT_START::~_', f'时长：{duration}.0秒',
                     f'SHOT 1: 第{index}组', '_::~OUTPUT_END::~_'])
        for index, duration in enumerate((15, 15, 15, 15, 9), 1)
    ]
    source = (chr(10) * 2).join(blocks)
    batch = build_batch(source, tmp_path, 'EP001', {'ratio': '16:9 横屏'})
    assert [item['duration'] for item in batch['items']] == [15, 15, 15, 15, 9]
    assert all(f'第{index}组' in item['prompt'] for index, item in enumerate(batch['items'], 1))


def test_structured_board_preserves_adopted_snapshot(desk):
    import json

    client, cid = desk
    url = '/agent/oneclick/workflow/EP001?creation=' + cid

    def draft(action):
        return json.dumps({'version': 1, 'groups': [{
            'id': 'G01', 'scene': '车站', 'duration': 5, 'continuity': '', 'details': '',
            'shots': [{'id': 'S01', 'start': 0, 'end': 5, 'camera': '中景',
                       'action': action, 'sound': '', 'details': ''}],
        }]}, ensure_ascii=False)

    initial, optimized = draft('收信'), draft('打开旧信')
    values = {'format': 'board-v1', 'result': initial, 'optimized': optimized,
              'adopted': 'optimized', 'adoptedContent': optimized}

    def save():
        version = client.get(url).json()['version']
        return client.put(url, json={'stage': 'board', 'version': version, 'values': values})

    assert save().status_code == 200
    values['optimized'] = draft('浏览信纸')
    assert save().status_code == 200
    readback = client.get(url).json()
    assert readback['documents']['board'] == optimized
    assert readback['values']['board']['result'] == initial
    assert readback['values']['board']['optimized'] == values['optimized']
    values['adoptedContent'] = draft('未选中的内容')
    assert save().status_code == 422
    values['adoptedContent'] = optimized
    values['result'] = initial.replace('"end": 5', '"end": 4')
    assert save().status_code == 422


def test_chapter_split_keeps_prose_starting_with_section_number():
    source = '# 第三章 匠气\n他拿起木块。\n第三节对上。他伸手去回忆那个温度。\n\n第四章 桂花糕\n他走出作坊。'
    from app.oneclick_sql import split_text
    chapters = split_text(source)
    assert len(chapters) == 2
    assert '第三节对上。' in chapters[0]
