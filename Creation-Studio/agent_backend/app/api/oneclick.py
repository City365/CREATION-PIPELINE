"""One-Click short-drama HTTP API router (thin route layer)."""

from fastapi import APIRouter, Depends, File, Header, Query, UploadFile

from app.core.deps import project_id
from app.schemas.oneclick import Begin, Edit, NewEpisode, TaskInfo, WorkflowConvert, WorkflowEdit
from app.services.oneclick import upload as upload_service
from app.services.oneclick import workflow as wf

router = APIRouter(prefix='/agent/oneclick', tags=['oneclick'])


@router.post('/upload')
async def upload_input(files: list[UploadFile] = File(...), project: str = Depends(project_id)):
    return await upload_service.parse_upload_files(files)


@router.get('/projects')
def projects(project: str = Depends(project_id)):
    return wf.get_projects(project)


@router.get('/projects/{cid}/asset-links')
def project_asset_links(cid: str, project: str = Depends(project_id)):
    return wf.get_project_asset_links(project, cid)


@router.post('/projects')
def new_task(body: Begin, project: str = Depends(project_id)):
    return wf.create_project(project, body)


@router.get('')
def state(project: str = Depends(project_id), creation: str = ''):
    return wf.get_state(project, creation)


@router.put('/projects/{cid}')
def update(cid: str, body: TaskInfo, project: str = Depends(project_id)):
    return wf.update_project(project, cid, body)


@router.delete('/projects/{cid}')
def remove(cid: str, project: str = Depends(project_id)):
    return wf.delete_project(project, cid)


@router.post('/episodes')
def add_episode(body: NewEpisode, project: str = Depends(project_id), creation: str = ''):
    return wf.add_episode(project, creation, body)


@router.get('/workspace')
def workspace(project: str = Depends(project_id), creation: str = '', episode_id: str = ''):
    return wf.get_workspace(project, creation, episode_id)


@router.get('/episodes/{eid}')
def episode_view(eid: str, project: str = Depends(project_id), creation: str = ''):
    return wf.get_episode(project, creation, eid)


@router.get('/catalog-document')
def document(path: str = Query(max_length=500), project: str = Depends(project_id), creation: str = ''):
    return wf.get_catalog_document(project, creation, path)


@router.put('/catalog-document')
def edit_document(body: Edit, project: str = Depends(project_id), creation: str = ''):
    return wf.edit_catalog_document(project, creation, body)


@router.get('/workflow/{eid}')
def workflow(eid: str, project: str = Depends(project_id), creation: str = ''):
    return wf.get_workflow(project, creation, eid)


@router.put('/workflow/{eid}')
def save(eid: str, body: WorkflowEdit, project: str = Depends(project_id), creation: str = ''):
    return wf.save_workflow(project, creation, eid, body)


@router.post('/workflow/{eid}/batch')
def batch(eid: str, project: str = Depends(project_id), creation: str = ''):
    return wf.run_batch(project, creation, eid)


@router.post('/workflow/{eid}/convert')
async def convert(
    eid: str,
    body: WorkflowConvert,
    project: str = Depends(project_id),
    creation: str = '',
    stream: bool = False,
    structured: bool = False,
    authorization: str | None = Header(default=None),
):
    return await wf.run_convert(
        project,
        creation,
        eid,
        body,
        stream=stream,
        structured=structured,
        authorization=authorization,
    )
