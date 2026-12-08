"""Conversation sessions, compaction, trajectory, and session-scoped run control API router."""

from fastapi import APIRouter, Depends, HTTPException

from app.core.deps import project_id
from app.core.state import LIVE_RUNS, RUN_EVENTS, locks
from app.persistence import conversations as conv_db
from app.persistence import harness_runs as run_store
from app.schemas.chat import CompactRequest, SupplementRequest
from app.schemas.run import RunStatusResponse, SupplementResponse
from app.schemas.session import (
    CompactResponse,
    Conversation,
    OkResponse,
    SessionResponse,
    SessionRunStatusResponse,
    TrajectoryResponse,
)
from app.services.chat import compaction, supplements
from app.services.chat.orchestrator import push_supplement
from app.services.sessions.service import canonical_session

router = APIRouter(prefix='/agent', tags=['sessions'])


@router.get('/sessions', response_model=list[SessionResponse], response_model_exclude_unset=True)
def sessions(project: str = Depends(project_id)):
    return [canonical_session(project, c) for c in conv_db.list_sessions(project)]


@router.put('/sessions/{sid}', response_model=OkResponse, response_model_exclude_unset=True)
def update(sid: str, c: Conversation, project: str = Depends(project_id)):
    if c.id != sid:
        raise HTTPException(400, '会话 ID 不一致')
    if (project, sid) in locks or run_store.busy(project, sid):
        raise HTTPException(409, '会话正在生成回复')
    conv_db.save(project, canonical_session(project, c.model_dump()))
    return {'ok': True}


@router.delete('/sessions/{sid}', response_model=OkResponse, response_model_exclude_unset=True)
def delete(sid: str, project: str = Depends(project_id)):
    if (project, sid) in locks:
        raise HTTPException(409, '请先停止生成')
    conv_db.delete(project, sid)
    return {'ok': True}


@router.post('/sessions/{sid}/supplements', response_model=SupplementResponse, response_model_exclude_unset=True)
def add_supplement_for_session(sid: str, body: SupplementRequest, project: str = Depends(project_id)):
    if not conv_db.get_session(project, sid):
        raise HTTPException(404, '会话不存在，请重新创建')
    return push_supplement(supplements.live_run(project, sid), body.text)


@router.get('/sessions/{sid}/trajectory', response_model=TrajectoryResponse, response_model_exclude_unset=True)
def trajectory(
    sid: str,
    offset: int | None = None,
    limit: int = 50,
    run_id: str | None = None,
    project: str = Depends(project_id),
):
    if not conv_db.get_session(project, sid):
        raise HTTPException(404, '会话不存在')
    if (offset is not None and offset < 0) or not 1 <= limit <= 100:
        raise HTTPException(400, '分页参数不正确')
    if run_id:
        result = conv_db.run_trajectory(project, sid, run_id, offset or 0, limit)
    else:
        result = conv_db.session_trajectory(project, sid, offset, limit)
    result['session_id'] = sid
    return result


@router.post('/sessions/{sid}/compact', response_model=CompactResponse, response_model_exclude_unset=True)
async def compact_session(sid: str, body: CompactRequest, project: str = Depends(project_id)):
    return await compaction.compact_session(sid, body, project)


@router.get('/sessions/{sid}/run', response_model=SessionRunStatusResponse, response_model_exclude_unset=True)
def session_run(sid: str, project: str = Depends(project_id)):
    info = LIVE_RUNS.get((project, sid))
    if not info:
        return {'active': False}
    return {
        'active': True,
        'run_id': info['run_id'],
        'started_at': info['started_at'],
        'sequence': len(RUN_EVENTS.get(info['run_id'], [])),
    }


@router.post(
    '/sessions/{sid}/requests/{request_id}/cancel',
    response_model=RunStatusResponse,
    response_model_exclude_unset=True,
)
def cancel_request(sid: str, request_id: str, project: str = Depends(project_id)):
    item = run_store.find_request(project, sid, request_id)
    if not item:
        raise HTTPException(404, '运行记录不存在')
    return run_store.cancel(project, item['id'])
