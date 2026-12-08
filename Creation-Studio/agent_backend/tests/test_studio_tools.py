"""创作台业务实体工具测试：studio_query 与强类型写入工具（含 X-Project-Id 透传与 readonly 拦截）。"""

import json

from app.agent.runtime import registry
from app.agent.tools import create_tools, studio_tools


def _invoke(tools, _tool_name, **kwargs):
    res = tools[_tool_name].invoke(kwargs)
    return res if isinstance(res, dict) else json.loads(getattr(res, 'content', '{}'))


def test_studio_query_routes_and_filters(monkeypatch):
    calls = []

    def fake_http(method, path, body=None, timeout=60, project_id=''):
        calls.append((method, path, body, project_id))
        if path == '/api/projects':
            return [{'id': 'p1', 'name': '狗蛋自传'}, {'id': 'p2', 'name': '首尔'}]
        if path.startswith('/api/assets/dir'):
            return {'rel': '人物', 'items': [{'name': '林清栀.png'}, {'name': '周牧.png'}]}
        if path == '/api/assets/library':
            return {'items': [{'name': '林清栀.png'}, {'name': '教室.png'}]}
        if path == '/api/media/tasks':
            return [{'title': '第1集'}, {'title': '第2集'}]
        if path.startswith('/api/media/episodes'):
            return {'episodes': [{'id': 'ep1', 'name': '第1集'}]}
        if path.startswith('/api/media'):
            return [{'rel': '2026/a.mp4'}, {'rel': '2026/b.mp4'}]
        if path == '/api/voices':
            return {'engine': 'sapi', 'voices': [{'name': '晓晓'}, {'name': '云扬'}]}
        if path == '/api/jobs':
            return [{'id': 'j1', 'status': 'done'}]
        return {}

    monkeypatch.setattr(create_tools, '_http', fake_http)
    tools = {t.name: t for t in studio_tools.build_studio_tools(project='p1', mode='readonly')}

    assert registry.risk_of('studio_query') == 'read_or_plan'
    assert registry.risk_of('bind_asset_subject') == 'workspace_write'

    r_proj = _invoke(tools, 'studio_query', entity='projects', query='狗蛋')
    assert r_proj['ok'] and r_proj['total'] == 1 and r_proj['items'][0]['id'] == 'p1'

    r_dir = _invoke(tools, 'studio_query', entity='assets', rel='人物', query='林清栀')
    assert r_dir['ok'] and r_dir['total'] == 1 and r_dir['items'][0]['name'] == '林清栀.png'

    r_media = _invoke(tools, 'studio_query', entity='media', limit=1)
    assert r_media['ok'] and r_media['truncated'] is True and len(r_media['items']) == 1

    r_tasks = _invoke(tools, 'studio_query', entity='media', query='tasks')
    assert r_tasks['ok'] and r_tasks['entity'] == 'media_tasks' and r_tasks['total'] == 2

    r_ep = _invoke(tools, 'studio_query', entity='episodes')
    assert r_ep['ok'] and r_ep['data']['episodes'][0]['id'] == 'ep1'

    r_v = _invoke(tools, 'studio_query', entity='voices', query='晓晓')
    assert r_v['ok'] and r_v['total'] == 1

    r_j = _invoke(tools, 'studio_query', entity='jobs')
    assert r_j['ok'] and r_j['total'] == 1

    # 所有调用必须显式透传 project_id='p1'
    assert all(c[3] == 'p1' for c in calls)


def test_studio_write_tools_typed_and_readonly_blocked(monkeypatch):
    calls = []

    def fake_http(method, path, body=None, timeout=60, project_id=''):
        calls.append((method, path, body, project_id))
        return {'ok': True, 'echo': body}

    monkeypatch.setattr(create_tools, '_http', fake_http)

    # readonly 档位全部拒绝写入
    ro = {t.name: t for t in studio_tools.build_studio_tools(project='p1', mode='readonly')}
    assert _invoke(ro, 'bind_asset_subject', rel='人物/a.png', subject='林清栀')['ok'] is False
    assert _invoke(ro, 'update_shot_slot', shot='S01', slot='first', source='人物/a.png')['ok'] is False
    assert _invoke(ro, 'assign_media_episode', action='create', name='第1集')['ok'] is False
    assert calls == []

    # workspace 档位正常走强类型 payload 并透传 projectId
    ws = {t.name: t for t in studio_tools.build_studio_tools(project='p1', mode='workspace')}
    assert _invoke(ws, 'bind_asset_subject', rel='人物/a.png', subject='林清栀')['ok'] is True
    assert (
        _invoke(ws, 'update_shot_slot', shot='S01', slot='first', source='人物/a.png', task_title='第1集')['ok'] is True
    )
    assert _invoke(ws, 'assign_media_episode', action='assign', episode_id='ep1', rels=['2026/a.mp4'])['ok'] is True

    # 不允许 delete / 未知 action
    assert _invoke(ws, 'assign_media_episode', action='delete', episode_id='ep1')['ok'] is False

    assert calls[0] == ('POST', '/api/assets/subject', {'rel': '人物/a.png', 'subject': '林清栀'}, 'p1')
    assert calls[1] == (
        'POST',
        '/api/assets/shot/slot',
        {'shot': 'S01', 'slot': 'first', 'source': '人物/a.png', 'taskTitle': '第1集'},
        'p1',
    )
    assert calls[2] == (
        'POST',
        '/api/media/episodes',
        {'action': 'assign', 'projectId': 'p1', 'episodeId': 'ep1', 'rels': ['2026/a.mp4']},
        'p1',
    )
