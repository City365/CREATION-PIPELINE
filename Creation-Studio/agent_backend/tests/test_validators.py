"""Batch 3 测试：validators 确定性校验器（提示词软检、参考媒体前置校验、成片 FFprobe 自动摘要）与 catalog 历史版本回滚。"""

import sqlite3

from fastapi.testclient import TestClient

from app import main
from app.agent.tools import create_tools, fs_tools, validators
from app.persistence import workspace_catalog
from app.services.workspace import project_files


def test_validate_prompt_file_checks_tags_and_placeholders():
    # 非提示词/分镜文档不触发
    assert validators.validate_prompt_file('文档/会议纪要.md', 'TODO <Picture 99>') == []

    # 合规分镜提示词无告警
    ok_text = '镜头1：使用 <Picture 1> 作为参考，<Subject 1> 在雨中转身，背景音 <Audio 1>。'
    assert validators.validate_prompt_file('视频提示词/EP001-提示词.md', ok_text) == []

    # 越界编号、中文尖括号、未闭合标签、占位符均应报软警告
    bad_text = '镜头2：<Picture 12> 与 <Audio 4>，还有《Subject 1》和 <Picture 2\nTODO 待补充'
    warnings = validators.validate_prompt_file('分镜/EP001-分镜.md', bad_text)
    joined = '\n'.join(warnings)
    assert '9 张参考图' in joined
    assert '3 段音频' in joined
    assert '中文尖括号' in joined
    assert '未闭合' in joined
    assert 'TODO' in joined


def test_fs_tools_write_and_edit_attach_prompt_warnings(tmp_path):
    tools = {t.name: t for t in fs_tools.build_local_tools(mode='workspace', roots=[str(tmp_path)])}
    target = tmp_path / 'EP001-提示词.md'

    written = tools['write_file'].invoke(
        {
            'path': str(target),
            'content': '第一镜：<Picture 11> 登场，TODO 补台词',
        }
    )
    assert written['ok'] is True
    assert target.is_file()
    assert written.get('warnings')
    assert any('9 张参考图' in w for w in written['warnings'])

    edited = tools['edit_file'].invoke(
        {
            'path': str(target),
            'target': '<Picture 11> 登场，TODO 补台词',
            'replacement': '<Picture 1> 登场，台词已定稿',
        }
    )
    assert edited['ok'] is True
    assert 'warnings' not in edited


def test_create_tools_media_precheck_and_wait_video_probe(tmp_path, monkeypatch):
    valid_img = tmp_path / 'ref.png'
    valid_img.write_bytes(b'\x89PNG\r\n\x1a\nfakedata')
    empty_img = tmp_path / 'empty.png'
    empty_img.write_bytes(b'')
    missing_img = tmp_path / 'missing.png'

    http_calls = []

    def fake_http(method, path, body=None, timeout=60, project_id=''):
        http_calls.append((method, path, body))
        if path == '/api/jobs' and method == 'GET':
            return {
                'jobs': [
                    {
                        'id': 'job-1',
                        'status': 'success',
                        'stage': 'done',
                        'progress': 100,
                        'outputs': [{'name': 'shot1.mp4', 'path': str(tmp_path / 'shot1.mp4')}],
                    }
                ]
            }
        if path == '/api/tools/probe':
            return {'duration': 10.0, 'width': 1280, 'height': 720, 'fps': 24, 'has_audio': False}
        return {'jobs': [{'id': 'job-1'}], 'items': [], 'defaultWorkflowId': 'wf-1'}

    monkeypatch.setattr(create_tools, '_http', fake_http)
    tools = {t.name: t for t in create_tools.build_creation_tools()}

    # 缺失文件：在发 HTTP 之前拦截
    res_missing = tools['submit_video_job'].invoke({'prompt': 'test', 'image_paths': [str(missing_img)]})
    assert res_missing['ok'] is False
    assert '不存在' in res_missing['error']
    assert http_calls == []

    # 0 字节文件：在发 HTTP 之前拦截
    res_empty = tools['generate_image'].invoke({'prompt': 'test', 'refs': [str(empty_img)]})
    assert res_empty['ok'] is False
    assert '0 字节' in res_empty['error']
    assert http_calls == []

    # wait_video_job 成功时自动附带 FFprobe 摘要与静音提醒
    res_wait = tools['wait_video_job'].invoke({'job_id': 'job-1', 'timeout_seconds': 30})
    assert res_wait['ok'] is True
    assert res_wait['probe']['duration'] == 10.0
    assert res_wait['probe']['width'] == 1280
    assert any('静音' in w for w in res_wait.get('warnings', []))

    # probe 抛异常时静默跳过，不影响成片返回
    def flaky_http(method, path, body=None, timeout=60, project_id=''):
        if path == '/api/tools/probe':
            raise RuntimeError('ffprobe unavailable')
        return fake_http(method, path, body, timeout, project_id)

    monkeypatch.setattr(create_tools, '_http', flaky_http)
    res_wait2 = tools['wait_video_job'].invoke({'job_id': 'job-1', 'timeout_seconds': 30})
    assert res_wait2['ok'] is True
    assert 'probe' not in res_wait2


def _init_catalog(root, project_id):
    ws = root / '.workspace'
    ws.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(ws / 'catalog.sqlite')
    db.execute('CREATE TABLE meta (project_id TEXT NOT NULL, schema_version INTEGER NOT NULL)')
    db.execute('INSERT INTO meta VALUES (?, 1)', (project_id,))
    db.execute(
        'CREATE TABLE files (file_id TEXT PRIMARY KEY, relative_path TEXT UNIQUE NOT NULL, digest TEXT NOT NULL, size INTEGER NOT NULL, version INTEGER NOT NULL, updated_at INTEGER NOT NULL)'
    )
    db.execute(
        'CREATE TABLE file_operations (id TEXT PRIMARY KEY, action TEXT NOT NULL, file_id TEXT NOT NULL, relative_path TEXT NOT NULL, actor TEXT NOT NULL, created_at INTEGER NOT NULL)'
    )
    db.commit()
    db.close()


def test_catalog_versions_and_rollback_api(tmp_path, monkeypatch):
    project_id = 'proj-rollback'
    _init_catalog(tmp_path, project_id)
    monkeypatch.setattr(project_files, 'project_root', lambda pid: tmp_path)

    doc_v1 = workspace_catalog.write_document(project_id, tmp_path, '剧本/EP001.md', '第一版正文', actor='agent')
    workspace_catalog.write_document(project_id, tmp_path, '剧本/EP001.md', '第二版改写', actor='agent')
    doc_v3 = workspace_catalog.write_document(project_id, tmp_path, '剧本/EP001.md', '第三版改坏了', actor='agent')
    fid = doc_v1['file_id']
    assert doc_v3['version'] == 3

    client = TestClient(main.app)
    r_list = client.get(f'/agent/catalog/files/{fid}/versions', headers={'X-Project-Id': project_id})
    assert r_list.status_code == 200
    body = r_list.json()
    assert body['ok'] is True
    assert body['file']['version'] == 3
    assert [v['version'] for v in body['versions']] == [2, 1]

    # 回滚到 v1 -> 当前版变为 v4，磁盘内容恢复为第一版，且 v3 被自动归档可二次撤回
    r_rb = client.post(
        f'/agent/catalog/files/{fid}/rollback', json={'version': 1}, headers={'X-Project-Id': project_id}
    )
    assert r_rb.status_code == 200
    rb = r_rb.json()
    assert rb['ok'] is True
    assert rb['rolled_back_to'] == 1
    assert rb['previous_version'] == 3
    assert rb['file']['version'] == 4
    assert (tmp_path / '剧本/EP001.md').read_text(encoding='utf-8') == '第一版正文'

    # 回滚后继续写入不应触发 409，且 v3 已归档可再次回滚
    r_list2 = client.get(f'/agent/catalog/files/{fid}/versions', headers={'X-Project-Id': project_id})
    assert [v['version'] for v in r_list2.json()['versions']] == [3, 2, 1]
    doc_v5 = workspace_catalog.write_document(project_id, tmp_path, '剧本/EP001.md', '第五版定稿', actor='agent')
    assert doc_v5['version'] == 5

    # 不存在的版本号返回 404
    r_404 = client.post(
        f'/agent/catalog/files/{fid}/rollback', json={'version': 99}, headers={'X-Project-Id': project_id}
    )
    assert r_404.status_code == 404
