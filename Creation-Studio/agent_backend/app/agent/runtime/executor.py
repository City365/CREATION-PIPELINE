"""Multi-round execution driver, rollover handoff prompts, and guarded operations."""

import asyncio
import hashlib
import inspect
import json
import uuid
from contextlib import suppress

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from app.core import identity
from app.core.logging import bind_log_context, get_logger
from app.persistence import harness_runs as run_store

from .exceptions import KEPT_REASONS, Rollover, RunStopped, encode, reason_text

logger = get_logger(__name__)


def rollover_prompt(index, limit, reason, plan=None, artifacts=None, note=''):
    """交接给下一轮的那条消息：点明轮次、以实际产物为准、交代剩下什么。"""
    steps = (plan or {}).get('steps') or []
    lines = []
    for at, step in enumerate(steps, 1):
        status = step.get('status')
        mark = 'x' if status == 'completed' else ('-' if status in ('blocked', 'failed') else ' ')
        lines.append(
            '  [%s] %d. %s  （%s）' % (mark, at, step.get('title') or step.get('id') or '', status or 'pending')
        )
    files = []
    for item in (artifacts or [])[:20]:
        name = item.get('name') or item.get('path') or item.get('id') or ''
        size = int(item.get('bytes') or item.get('size') or 0)
        files.append('  - ' + str(name) + (('  ' + str(max(1, round(size / 1024))) + ' KB') if size else ''))
    why = {
        'model_calls_exceeded': '模型调用次数用完了',
        'tool_calls_exceeded': '工具调用次数用完了',
        'deadline_exceeded': '这一轮的时长用完了',
        'total_tokens_exceeded': '上下文贴到窗口上限了',
        'context_budget_exceeded': '上下文体积超预算了',
    }.get(reason, reason)
    body = (note or '').strip()
    return (
        '<auto_round>\nRound: %d/%d\n上一轮因为「%s」结束，但任务没有完成。这一轮在同一个会话里接着做，不要从头再来。\n\n'
        '进度快照：\n%s\n%s%s\n\n'
        '要求：\n'
        '1. 以工作区里的实际文件和工具结果为准，先读回已经写好的产物，不要重写已经完成的内容；\n'
        '2. 从第一个未完成的步骤接着做，每完成一步立刻用 record_step_result 记录；\n'
        '3. 不要重建计划；需要补步骤就在现有计划上追加；\n'
        '4. 这一轮做不完就停在干净的位置（已完成的落盘、步骤记录好），下一轮会自动接着来。\n'
        '</auto_round>'
    ) % (
        index,
        limit,
        why,
        ('\n'.join(lines) if lines else '  （还没有计划步骤记录）'),
        ('\n已落盘文件：\n' + '\n'.join(files) if files else ''),
        ('\n\n上一轮的交接说明：' + body[:600] if body else ''),
    )


def _prepare_accepts_req(prepare):
    """prepare 现在要接收这一轮的请求（换轮会换请求体）。旧的两参/零参写法继续支持。"""
    try:
        params = list(inspect.signature(prepare).parameters.values())
    except (TypeError, ValueError):
        return True
    return len([p for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]) > 0


async def _open_round(req, project, prepare, policy, index, parent=None, checkpoint=None):
    """开一轮：认领一条 run、装上额度、跑准备阶段，返回 (ctx, response)。"""
    from . import runtime as runtime_mod

    round_req = req
    accepts = _prepare_accepts_req(prepare)
    if index > 1:
        plan = (parent.receipt or {}).get('plan')
        artifacts = (parent.receipt or {}).get('artifacts') or []
        round_req = req.model_copy(
            update={
                'client_request_id': str(uuid.uuid4()),
                'parent_run_id': parent.run_id,
                'text': rollover_prompt(
                    index, parent.round_limit, parent.reason, plan, artifacts, note=getattr(parent, 'rollover_note', '')
                ),
            }
        )
    fingerprint = hashlib.sha256(
        json.dumps(round_req.model_dump(exclude={'client_request_id'}), ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    try:
        payload, created = run_store.claim(
            project,
            round_req.session_id,
            round_req.client_request_id or str(uuid.uuid4()),
            fingerprint,
            seconds=policy['seconds'],
            principal=identity.current.get(),
        )
    except run_store.Conflict as exc:
        raise HTTPException(409, {'message': str(exc), 'run_id': exc.run_id})
    if not created:
        raise HTTPException(409, {'message': '这一轮已经在执行', 'run_id': payload['id']})
    ctx = runtime_mod.Runtime(project, payload, seconds=policy['seconds'])
    ctx.resume_checkpoint = checkpoint if index == 1 else None
    ctx.model_timeout = policy['model_timeout']
    ctx.policy = policy
    ctx.budget.limits.update(model_calls=policy['model_calls'], tool_calls=policy['tool_calls'])
    if policy.get('output_tokens'):
        ctx.budget.limits['output_tokens'] = int(policy['output_tokens'])
    ctx.round = index
    ctx.round_limit = int(policy.get('rounds') or ctx.round_limit)
    if parent is not None:
        ctx.carry_plan = (parent.receipt or {}).get('plan')
        ctx.carry_artifacts = (parent.receipt or {}).get('artifacts') or []
        ctx.rounds = (list(parent.rounds) + [parent.round_summary()])[-20:]
        history = list(parent.progress_history) + [parent.progress_sig()]
        stalled = len(history) >= 2 and history[-1] == history[-2]
        ctx.stall = (parent.stall + 1) if stalled else 0
        ctx.progress_history = history[-6:]
    runtime_mod.ACTIVE[(project, ctx.run_id)] = ctx
    runtime_mod.current.set(ctx)
    run_store.update(
        project,
        ctx.run_id,
        original_request=round_req.model_dump(),
        parent_run_id=getattr(round_req, 'parent_run_id', None),
        execution_policy=policy,
        round=index,
        round_limit=ctx.round_limit,
        rounds=ctx.rounds,
        status='preparing',
        phase='preparing',
    )
    try:
        with bind_log_context(project_id=project, session_id=round_req.session_id, run_id=ctx.run_id):
            logger.info('Opening round %s/%s', index, ctx.round_limit)
            response = await ctx.guarded(prepare(round_req) if accepts else prepare())
    except BaseException as exc:
        if isinstance(exc, asyncio.CancelledError):
            ctx.reason = ctx.reason or 'client_disconnected'
        with bind_log_context(project_id=project, session_id=round_req.session_id, run_id=ctx.run_id):
            logger.warning('Prepare failed for round %s: %s: %s', index, type(exc).__name__, exc)
        public_error = (
            exc.detail
            if isinstance(exc, HTTPException) and isinstance(exc.detail, str)
            else '任务准备未完成，请检查配置或取消状态。'
        )
        ctx.receipt['error'] = public_error
        ctx.persist({'type': 'error', 'message': public_error})
        ctx.finish()
        if isinstance(exc, RunStopped):
            raise HTTPException(409, {'message': '任务准备已停止', 'run_id': ctx.run_id, 'reason_code': exc.reason})
        if isinstance(exc, HTTPException):
            raise HTTPException(exc.status_code, {'message': public_error, 'run_id': ctx.run_id})
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise HTTPException(503, {'message': public_error, 'run_id': ctx.run_id})
    run_store.update(project, ctx.run_id, status='running', phase='running')
    return ctx, response


async def execute(req, project, prepare):
    from . import recovery
    from .policy import profile

    checkpoint = None
    if getattr(req, 'parent_run_id', None):
        parent, checkpoint = recovery.load(project, req.parent_run_id)
        original = {
            k: v
            for k, v in parent.get('original_request', {}).items()
            if k not in ('client_request_id', 'parent_run_id')
        }
        if req.model_dump(exclude={'client_request_id', 'parent_run_id'}) != original:
            raise HTTPException(409, '恢复参数必须与原运行一致，请新建任务修改配置')

    policy = profile(req)
    # 同一个请求编号又来了：直接把已有事件重放一遍，绝不重复执行一遍。
    if req.client_request_id:
        body = run_store.find_request(project, req.session_id, req.client_request_id)
        if body:
            if (
                body.get('input_hash')
                != hashlib.sha256(
                    json.dumps(
                        req.model_dump(exclude={'client_request_id'}), ensure_ascii=False, sort_keys=True
                    ).encode()
                ).hexdigest()
            ):
                raise HTTPException(409, {'message': '同一请求编号不能用于不同内容', 'run_id': body['id']})
            if body['status'] not in run_store.TERMINAL:
                raise HTTPException(409, {'message': '请求已经在执行', 'run_id': body['id']})

            async def replay():
                after = 0
                while True:
                    items = run_store.events(project, body['id'], after, 100)
                    if not items:
                        break
                    for item in items:
                        after = item['sequence']
                        yield encode(item)

            return StreamingResponse(replay(), media_type='text/event-stream', headers={'X-Agent-Run-Id': body['id']})
    ctx, response = await _open_round(req, project, prepare, policy, 1, checkpoint=checkpoint)

    async def stream():
        holder = {'ctx': ctx, 'response': response}
        index = 1
        while True:
            cur = holder['ctx']
            res = holder['response']
            iterator = res.body_iterator.__aiter__()
            step = None
            rollover = None
            try:
                while True:
                    if step is None:
                        step = asyncio.ensure_future(anext(iterator))
                    while True:
                        for item in cur.drain():
                            yield cur.persist(item)
                        if cur.paused:
                            await asyncio.sleep(0.1)
                            continue
                        cur.check()
                        done, _ = await asyncio.wait({step}, timeout=0.1)
                        if done:
                            break
                    try:
                        raw = step.result()
                    except StopAsyncIteration:
                        break
                    finally:
                        step = None
                    text = raw.decode() if isinstance(raw, bytes) else raw
                    for block in text.strip().split('\n\n'):
                        if block.startswith('data: '):
                            yield cur.persist(json.loads(block[6:]))
            except Rollover as exc:
                rollover = exc
            except RunStopped as exc:
                cur.reason = exc.reason
                yield cur.persist(
                    {
                        'type': 'error',
                        'message': reason_text(exc.reason),
                        'reason_code': exc.reason,
                        'kept': exc.reason in KEPT_REASONS,
                    }
                )
            except (asyncio.CancelledError, GeneratorExit):
                cur.reason = cur.reason or 'client_disconnected'
                raise
            finally:
                if step is not None and not step.done():
                    step.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await step
                if cur.decision_event is not None and not cur.decision_event.is_set():
                    cur.decision_event.set()
                with suppress(asyncio.CancelledError, Exception):
                    await iterator.aclose()
            if rollover is None:
                terminal = cur.finish()
                yield encode(terminal)
                break
            cur.reason = rollover.reason
            cur.receipt['rolled_over'] = True
            cur.receipt['rollover_reason'] = rollover.reason
            cur.finish()
            previous = cur.round_summary()
            previous['reason_text'] = reason_text(rollover.reason)
            index += 1
            try:
                nxt, nres = await _open_round(req, project, prepare, policy, index, parent=cur)
            except HTTPException as exc:
                detail = exc.detail if isinstance(exc.detail, dict) else {'message': str(exc.detail)}
                yield cur.persist(
                    {
                        'type': 'error',
                        'message': '换轮失败：' + str(detail.get('message') or ''),
                        'reason_code': 'rollover_failed',
                        'kept': True,
                    }
                )
                break
            holder = {'ctx': nxt, 'response': nres}
            yield nxt.persist(
                {
                    'type': 'round_started',
                    'round': index,
                    'round_limit': nxt.round_limit,
                    'previous': previous,
                    'previous_run_id': cur.run_id,
                    'run_id': nxt.run_id,
                }
            )

    return StreamingResponse(
        stream(),
        media_type='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no', 'X-Agent-Run-Id': ctx.run_id},
    )


async def operation(req, project, sid, kind, execute_operation):
    from . import runtime as runtime_mod

    fingerprint = hashlib.sha256(
        json.dumps({'kind': kind, **req.model_dump(exclude={'client_request_id'})}, sort_keys=True).encode()
    ).hexdigest()
    try:
        payload, created = run_store.claim(project, sid, req.client_request_id or str(uuid.uuid4()), fingerprint)
    except run_store.Conflict as exc:
        raise HTTPException(409, {'message': str(exc), 'run_id': exc.run_id})
    if not created:
        if payload['status'] == 'succeeded':
            return payload['result']
        raise HTTPException(409, {'message': '操作已经存在，请查看运行状态', 'run_id': payload['id']})
    ctx = runtime_mod.Runtime(project, payload)
    ctx.receipt = {
        'id': ctx.run_id,
        'session_id': sid,
        'status': 'running',
        'started_at': payload['started_at'],
        'operation': kind,
    }
    token = runtime_mod.current.set(ctx)
    run_store.update(project, ctx.run_id, status='running', phase=kind)
    try:
        result = await ctx.guarded(execute_operation())
        result = {**result, 'run_id': ctx.run_id}
        ctx.receipt.update(status='completed', finished_at=run_store.now())
        run_store.update(project, ctx.run_id, result=result)
        return result
    except asyncio.CancelledError:
        ctx.reason = ctx.reason or 'client_disconnected'
        raise
    finally:
        if ctx.receipt['status'] == 'running':
            ctx.receipt['status'] = 'failed'
        ctx.finish()
        runtime_mod.current.reset(token)
