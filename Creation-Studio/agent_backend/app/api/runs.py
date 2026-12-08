"""Run status, cancellation, events, supplements, recovery, resume, decision, and executions API router."""

from fastapi import APIRouter, Depends, Header, HTTPException

from app.agent.runtime import recovery, runtime
from app.core.deps import project_id
from app.core.state import LIVE_RUNS, RUN_ENDED, RUN_EVENTS
from app.persistence import conversations as conv_db
from app.persistence import harness_runs as run_store
from app.schemas.chat import ChatRequest, SupplementRequest
from app.schemas.run import (
    ActiveRunsResponse,
    DecisionRequest,
    ExecutionEventsResponse,
    ExecutionProjectionResponse,
    ExecutionResponse,
    RecoveryStatusResponse,
    ResumeRequest,
    RunDecisionResponse,
    RunEventsResponse,
    RunStatusResponse,
    SupplementResponse,
    SupplementSnapshotResponse,
)
from app.services.chat import supplements
from app.services.chat.orchestrator import execute_chat, normalize_skill_request, push_supplement
from app.services.runs import run_events as run_event_log

router = APIRouter(prefix='/agent', tags=['runs'])


@router.post('/runs/{run_id}/supplements', response_model=SupplementResponse, response_model_exclude_unset=True)
def add_supplement(run_id: str, body: SupplementRequest, project: str = Depends(project_id)):
    return push_supplement(supplements.channel(project, run_id), body.text)


@router.get('/runs/{run_id}/supplements', response_model=SupplementSnapshotResponse, response_model_exclude_unset=True)
def read_supplements(run_id: str, project: str = Depends(project_id)):
    channel = supplements.channel(project, run_id)
    if not channel:
        raise HTTPException(404, '运行记录不存在')
    return channel.snapshot()


@router.get('/executions/{run_id}', response_model=ExecutionResponse, response_model_exclude_unset=True)
def execution(run_id: str, project: str = Depends(project_id)):
    durable = run_store.get(project, run_id)
    run = (durable or {}).get('execution') or conv_db.get_run(project, run_id)
    if not run:
        raise HTTPException(404, '执行记录不存在')
    return run


@router.get('/executions/{run_id}/events', response_model=ExecutionEventsResponse, response_model_exclude_unset=True)
def execution_events(run_id: str, after: int = 0, limit: int = 2000, project: str = Depends(project_id)):
    if after < 0 or not 1 <= limit <= 20000:
        raise HTTPException(400, '分页参数不正确')
    data = conv_db.run_events_of(project, run_id, after, limit)
    if not data['total']:
        durable = run_store.get(project, run_id)
        if not ((durable or {}).get('execution') or conv_db.get_run(project, run_id)):
            raise HTTPException(404, '执行记录不存在')
    return {**data, 'run_id': run_id, 'after': after}


@router.get(
    '/executions/{run_id}/projection',
    response_model=ExecutionProjectionResponse,
    response_model_exclude_unset=True,
)
def execution_projection(run_id: str, project: str = Depends(project_id)):
    durable = run_store.get(project, run_id)
    saved = (durable or {}).get('execution') or conv_db.get_run(project, run_id)
    if not saved:
        raise HTTPException(404, '执行记录不存在')
    events = conv_db.run_events_of(project, run_id)['items']
    if not events:
        return {'run_id': run_id, 'events': 0, 'tracked': False, 'identical': None, 'diff': []}
    replayed = run_event_log.project(events)
    diff = sorted(k for k in set(replayed) | set(saved) if replayed.get(k) != saved.get(k))
    return {
        'run_id': run_id,
        'events': len(events),
        'tracked': True,
        'identical': not diff,
        'diff': diff,
        'projection': replayed,
    }


@router.get('/runs/active', response_model=ActiveRunsResponse, response_model_exclude_unset=True)
def active_runs(project: str = Depends(project_id)):
    items = []
    for (proj, sid), info in list(LIVE_RUNS.items()):
        if proj != project:
            continue
        items.append(
            {
                'session_id': sid,
                'run_id': info['run_id'],
                'started_at': info['started_at'],
                'sequence': len(RUN_EVENTS.get(info['run_id'], [])),
            }
        )
    return {'items': items}


@router.get('/runs/{run_id}', response_model=RunStatusResponse, response_model_exclude_unset=True)
def run_status(run_id: str, project: str = Depends(project_id)):
    item = run_store.get(project, run_id)
    if not item:
        raise HTTPException(404, '运行记录不存在')
    return item


@router.post('/runs/{run_id}/cancel', response_model=RunStatusResponse, response_model_exclude_unset=True)
def cancel_run(run_id: str, project: str = Depends(project_id)):
    if run_store.get(project, run_id):
        return run_store.cancel(project, run_id)
    for (proj, _sid), info in list(LIVE_RUNS.items()):
        if proj == project and info.get('run_id') == run_id:
            task = info.get('task')
            if task and not task.done():
                task.cancel()
            return {'ok': True, 'run_id': run_id, 'status': 'cancelled'}
    raise HTTPException(404, '运行记录不存在')


@router.get('/runs/{run_id}/events', response_model=RunEventsResponse, response_model_exclude_unset=True)
def run_events(run_id: str, after: int = 0, limit: int = 100, project: str = Depends(project_id)):
    durable = run_store.get(project, run_id)
    if after < 0 or not 1 <= limit <= 100:
        raise HTTPException(400, '分页参数不正确')
    if durable:
        items = run_store.events(project, run_id, after, limit)
        return {'items': items, 'next_after': items[-1]['sequence'] if items else after}
    buffer = RUN_EVENTS.get(run_id)
    if buffer is None:
        raise HTTPException(404, '运行记录不存在')
    items = [item for item in buffer if int(item.get('sequence', 0)) > after][:limit]
    return {
        'items': items,
        'next_after': items[-1]['sequence'] if items else after,
        'finished': run_id in RUN_ENDED,
    }


@router.get('/runs/{run_id}/recovery', response_model=RecoveryStatusResponse, response_model_exclude_unset=True)
def recovery_status(run_id: str, project: str = Depends(project_id)):
    item = run_store.get(project, run_id)
    if not item:
        raise HTTPException(404, '原运行不存在')
    checkpoint = recovery.get(project, run_id)
    return {
        'checkpoint_available': bool(checkpoint),
        'created_at': (checkpoint or {}).get('created_at'),
        'uncertain_writes': recovery.uncertain(project, run_id),
    }


@router.post('/runs/{run_id}/resume')
async def resume_run(
    run_id: str,
    body: ResumeRequest,
    project: str = Depends(project_id),
    authorization: str | None = Header(default=None),
):
    if not runtime.enabled(project):
        raise HTTPException(409, '项目未启用 Harness')
    parent, _checkpoint = recovery.load(project, run_id)
    request = parent.get('original_request')
    if not request:
        raise HTTPException(409, '原运行没有恢复参数')
    request = {**request, 'client_request_id': body.client_request_id, 'parent_run_id': run_id}
    req, picks = normalize_skill_request(ChatRequest(**request), project)
    return await execute_chat(req, project, authorization, picks)


@router.post('/runs/{run_id}/decision', response_model=RunDecisionResponse, response_model_exclude_unset=True)
async def run_decision(run_id: str, body: DecisionRequest, project: str = Depends(project_id)):
    ctx = runtime.ACTIVE.get((project, run_id))
    if ctx is None:
        item = run_store.get(project, run_id)
        state = ((item or {}).get('decision') or {}).get('state')
        if item and state not in (None, 'pending'):
            return {'ok': True, 'already': True, 'decision': item.get('decision'), 'status': item.get('status')}
        raise HTTPException(409, '这条运行没有在等待决策（可能已经结束，或这个决定已经处理过了）')
    result = ctx.decide(body.action, body.note)
    if result is None:
        raise HTTPException(409, '这条运行没有在等待决策（可能已经结束，或这个决定已经处理过了）')
    return {'ok': True, 'decision': result, 'limits': dict(ctx.budget.limits), 'status': result.get('state')}
