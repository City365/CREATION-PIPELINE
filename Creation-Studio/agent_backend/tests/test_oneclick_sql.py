import pytest
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

from app.api.oneclick import router as oneclick_router
from app.core.deps import project_id
from app.services.workspace import project_files


@pytest.fixture
def desk(tmp_path, monkeypatch):
    roots = {p: tmp_path / p for p in ('p1', 'p2')}
    for root in roots.values():
        root.mkdir()
    monkeypatch.setattr(project_files, 'project_root', lambda p: roots[p])

    def project(x_project_id: str = Header(...)):
        if x_project_id not in roots:
            raise HTTPException(403)
        return x_project_id

    app = FastAPI()
    app.include_router(oneclick_router)
    app.dependency_overrides[project_id] = project
    return TestClient(app), roots


def payload():
    return {
        'title': 'SQL测试',
        'mode': 'novel',
        'summary': '简介',
        'chapterCount': 2,
        'files': [{'name': '小说.txt', 'content': '第一章 雨夜\n小说内容。\n第二章 来信\n第二段。'}],
    }


def test_sql_lifecycle_and_no_document_disk_reads(desk, monkeypatch):
    c, roots = desk
    h = {'X-Project-Id': 'p1'}
    response = c.post('/agent/oneclick/projects', headers=h, json=payload())
    assert response.status_code == 200, response.text
    cid = response.json()['id']
    assert len(response.json()['series']['episodes']) == 2
    assert c.get('/agent/oneclick/episodes/EP001', headers=h, params={'creation': cid}).status_code == 200
    assert (roots['p1'] / 'project/production.sqlite').is_file()
    assert not (roots['p1'] / '一键成片').exists()
    with monkeypatch.context() as m:

        def no_read(*args, **kwargs):
            raise AssertionError('不得读取本地文档')

        m.setattr(type(roots['p1']), 'read_text', no_read)
        assert c.get('/agent/oneclick/projects', headers=h).status_code == 200
        assert c.get('/agent/oneclick', headers=h, params={'creation': cid}).status_code == 200
        assert c.get('/agent/oneclick/workflow/EP001', headers=h, params={'creation': cid}).status_code == 200
    workflow = c.get('/agent/oneclick/workflow/EP001', headers=h, params={'creation': cid}).json()
    body = {
        'stage': 'script',
        'version': workflow['version'],
        'values': {'input': workflow['source'], 'result': '# 剧本\n台词。', 'optimized': '调整稿'},
    }
    assert c.put('/agent/oneclick/workflow/EP001', headers=h, params={'creation': cid}, json=body).status_code == 200
    assert c.put('/agent/oneclick/workflow/EP001', headers=h, params={'creation': cid}, json=body).status_code == 409
    assert (
        c.get('/agent/oneclick/workflow/EP001', headers=h, params={'creation': cid}).json()['documents']['script']
        == '# 剧本\n台词。'
    )
    assert c.get('/agent/oneclick/projects', headers={'X-Project-Id': 'p2'}).json()['items'] == []
    assert c.get('/agent/oneclick', headers={'X-Project-Id': 'p2'}, params={'creation': cid}).status_code == 404
    assert (
        c.post('/agent/oneclick/episodes', headers=h, params={'creation': cid}, json={'title': '新集'}).json()['id']
        == 'EP003'
    )
    assert (
        c.put(
            '/agent/oneclick/projects/' + cid, headers=h, json={'title': '改名', 'summary': '新简介', 'chapterCount': 3}
        ).status_code
        == 200
    )
    assert c.delete('/agent/oneclick/projects/' + cid, headers=h).status_code == 200
    assert c.get('/agent/oneclick/projects', headers=h).json()['items'] == []


def test_reject_external_path_and_symlink(desk):
    c, roots = desk
    h = {'X-Project-Id': 'p1'}
    body = payload()
    body['files'] = [{'name': '../other.txt', 'content': '不允许'}]
    assert c.post('/agent/oneclick/projects', headers=h, json=body).status_code == 422
    assert c.get('/agent/oneclick', headers=h, params={'creation': '../outside'}).status_code == 404
