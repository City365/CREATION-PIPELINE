"""Production upload must not construct or expose legacy filesystem routes."""

import io
import zipfile
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

from app.api.oneclick import router as oneclick_router
from app.core.deps import project_id


def test_sql_upload_is_independent_and_bounded():
    assert not (Path(__file__).resolve().parents[1] / 'app' / 'oneclick.py').exists()

    def project(x_project_id: str = Header(...)):
        if x_project_id != 'allowed':
            raise HTTPException(403)
        return x_project_id

    app = FastAPI()
    app.include_router(oneclick_router)
    app.dependency_overrides[project_id] = project
    client = TestClient(app)
    headers = {'X-Project-Id': 'allowed'}
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, 'w') as archive:
        archive.writestr('chapter2.md', '# 第二章')
        archive.writestr('chapter1.md', '# 第一章')
    response = client.post(
        '/agent/oneclick/upload', headers=headers, files={'files': ('novel.zip', raw.getvalue(), 'application/zip')}
    )
    assert response.status_code == 200
    assert [item['name'] for item in response.json()['files']] == ['chapter1.md', 'chapter2.md']
    assert (
        client.post(
            '/agent/oneclick/upload', headers={'X-Project-Id': 'foreign'}, files={'files': ('a.md', b'text')}
        ).status_code
        == 403
    )
    with zipfile.ZipFile(raw := io.BytesIO(), 'w') as archive:
        archive.writestr('../outside.md', 'unsafe')
    assert (
        client.post('/agent/oneclick/upload', headers=headers, files={'files': ('bad.zip', raw.getvalue())}).status_code
        == 422
    )
    paths = app.openapi()['paths']
    assert set(paths['/agent/oneclick/upload']) == {'post'}
    assert '/agent/oneclick/document' not in paths
    assert '/agent/oneclick/tree' not in paths
