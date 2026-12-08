"""Workspace, knowledge, plugins, and skills HTTP API router (thin route layer)."""

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from app.core.deps import project_id
from app.persistence import conversations as conv_db
from app.persistence import workspace as ws_db
from app.persistence import workspace_catalog
from app.schemas.workspace import (
    CatalogRollbackRequest,
    KnowledgeInput,
    OpenWorkspaceFile,
    PluginInput,
    RegisterFileInput,
    SkillInstallInput,
)
from app.services.workspace import files as ws_service
from app.services.workspace import project_files

router = APIRouter(prefix='/agent', tags=['workspace'])


@router.get('/workspace/tree')
def tree(path: str = '', offset: int = 0, project: str = Depends(project_id)):
    return project_files.directory(project, path, offset)


@router.post('/workspace/open')
def open_file(body: OpenWorkspaceFile, project: str = Depends(project_id)):
    return project_files.open_relative(project, body.relative_path)


@router.post('/workspace/register')
def register_file(body: RegisterFileInput, project: str = Depends(project_id)):
    item = project_files.register_existing(
        project, body.session_id, body.path, origin='input' if body.origin == 'input' else 'generated'
    )
    return {k: v for k, v in item.items() if k != 'text'}


@router.get('/workspace/session-files')
def session_files(session_id: str, kind: str = 'output', page: int = 1, project: str = Depends(project_id)):
    if not conv_db.get_session(project, session_id):
        raise HTTPException(404, '所属对话不存在')
    return project_files.page(project, session_id, kind, page)


@router.get('/workspace/files/{file_id}/versions/{version}')
def version_file(file_id: str, version: int, project: str = Depends(project_id)):
    return ws_service.get_version_response(project, file_id, version)


@router.get('/workspace/files/{file_id}/versions')
def versions(file_id: str, project: str = Depends(project_id)):
    return ws_service.list_versions(project, file_id)


@router.get('/workspace/files')
def files(session_id: str | None = None, collection_id: str | None = None, project: str = Depends(project_id)):
    return ws_db.list_files(project, session_id, collection_id)


@router.post('/workspace/files')
async def upload(
    file: UploadFile = File(...),
    session_id: str | None = Form(None),
    collection_id: str | None = Form(None),
    project: str = Depends(project_id),
):
    data = await file.read(ws_service.MAX_BYTES + 1)
    return await run_in_threadpool(
        ws_service.save_upload, project, file.filename or 'file', data, session_id, collection_id
    )


@router.get('/workspace/files/{file_id}')
def file_info(file_id: str, project: str = Depends(project_id)):
    item = ws_service.file_record(project, file_id)
    return {k: v for k, v in item.items() if k != 'text'}


@router.get('/workspace/files/{file_id}/raw')
def raw_file(
    file_id: str,
    project: str | None = None,
    x_project_id: str | None = Header(default=None, alias='X-Project-Id'),
):
    pid = str(project or x_project_id or '').strip()
    if not pid:
        raise HTTPException(422, '缺少项目 ID')
    return ws_service.raw_file_response(pid, file_id)


@router.get('/workspace/files/{file_id}/preview')
def preview(file_id: str, sheet: int = 0, project: str = Depends(project_id)):
    return ws_service.preview_file(project, file_id, sheet)


@router.get('/workspace/files/{file_id}/content')
def content(file_id: str, start: int = 0, limit: int = 6000, project: str = Depends(project_id)):
    item = ws_service.file_record(project, file_id)
    return ws_service.read_document(project, item['session_id'], file_id, start, limit)


@router.get('/workspace/files/{file_id}/download')
def download(file_id: str, project: str = Depends(project_id)):
    item = ws_service.file_record(project, file_id)
    return FileResponse(ws_service.file_path(item), filename=item['name'], media_type='application/octet-stream')


@router.post('/workspace/files/{file_id}/reveal')
def reveal(file_id: str, project: str = Depends(project_id)):
    return ws_service.reveal_file(project, file_id)


@router.delete('/workspace/files/{file_id}')
def remove_file(file_id: str, project: str = Depends(project_id)):
    return ws_service.remove_file(project, file_id)


@router.get('/knowledge')
def knowledge(project: str = Depends(project_id)):
    return ws_db.list_knowledge(project)


@router.post('/knowledge')
def create_knowledge(body: KnowledgeInput, project: str = Depends(project_id)):
    return ws_service.create_knowledge(project, body)


@router.put('/knowledge/{id}')
def edit_knowledge(id: str, body: KnowledgeInput, project: str = Depends(project_id)):
    return ws_service.edit_knowledge(project, id, body)


@router.delete('/knowledge/{id}')
def delete_knowledge(id: str, project: str = Depends(project_id)):
    return ws_service.delete_knowledge(project, id)


@router.get('/plugins')
def list_plugins(project: str = Depends(project_id)):
    return ws_service.list_plugins_masked(project)


@router.post('/plugins')
def create_plugin(body: PluginInput, project: str = Depends(project_id)):
    return ws_service.create_plugin(project, body)


@router.put('/plugins/{id}')
def edit_plugin(id: str, body: PluginInput, project: str = Depends(project_id)):
    return ws_service.edit_plugin(project, id, body)


@router.delete('/plugins/{id}')
def delete_plugin(id: str, project: str = Depends(project_id)):
    return ws_service.delete_plugin(project, id)


@router.get('/skills')
def list_skills(project: str = Depends(project_id)):
    from app.agent.skills.skills import all_skills

    return {'items': all_skills(project)}


@router.post('/skills/install')
def install_skill(body: SkillInstallInput, project: str = Depends(project_id)):
    return ws_service.install_skill(body)


@router.post('/skills/upload')
async def upload_skill(
    file: UploadFile = File(...),
    name: str | None = Form(None),
    project: str = Depends(project_id),
):
    from app.agent.skills.skill_library import MAX_ZIP_BYTES

    data = await file.read(MAX_ZIP_BYTES + 1)
    return ws_service.upload_skill_zip(name, data)


@router.get('/catalog/files/{file_id}/versions')
def catalog_file_versions(file_id: str, project: str = Depends(project_id)):
    root = project_files.project_root(project)
    current = workspace_catalog.lookup(project, root, file_id=file_id)
    if not current:
        raise HTTPException(404, '项目文档不存在')
    history = workspace_catalog.versions(project, root, file_id)
    return {'ok': True, 'file': current, 'versions': history}


@router.post('/catalog/files/{file_id}/rollback')
def catalog_file_rollback(file_id: str, body: CatalogRollbackRequest, project: str = Depends(project_id)):
    root = project_files.project_root(project)
    return workspace_catalog.rollback(project, root, file_id, body.version, actor='user')
