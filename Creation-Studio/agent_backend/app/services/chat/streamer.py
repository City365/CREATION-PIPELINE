"""LangGraph SSE stream execution, overflow auto-compaction retry, and background disconnect decoupling."""

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import uuid
from urllib.parse import quote

from fastapi.responses import StreamingResponse

from app.agent.runtime import context as harness_context
from app.agent.runtime import runtime
from app.agent.runtime.completion import validate as validate_completion
from app.agent.tools.create_tools import _http
from app.core.exceptions import is_context_overflow, translate_chat_error
from app.core.state import BG_TASKS, LIVE_RUNS, RUN_ENDED, RUN_EVENTS, locks, prune_runs
from app.persistence import conversations as conv_db
from app.persistence import harness_runs as run_store
from app.services.chat import choice_rescue, supplements
from app.services.chat.execution import content_text, tick
from app.services.runs import run_events as run_event_log
from app.services.workspace import files as ws_files
from app.services.workspace import project_files

logger = logging.getLogger(__name__)

_IMAGE_INTENT = re.compile(
    r'(生成|画|绘制|出图|做|设计|来一张|来一张图|给我)[^。；\n]{0,12}?(图片|插画|壁纸|海报|封面|头像|照片|配图|插图|主视觉|图)(?!像头)',
    re.I,
)


async def _empty_stream():
    if False:
        yield None


def launch_background_sse(
    *,
    project: str,
    req,
    c: dict,
    run_id: str,
    file_root,
    ctx,
    cfg: dict,
    model,
    graph,
    history: list,
    tools_ok: bool,
    skill_names: str,
    receipt: dict,
    pending,
    media_files: list,
    guard,
    cycle_trace,
    supplement_channel,
    supplement_middleware,
    ask_rounds_fn,
    tool_detail_fn,
    tool_result_detail_fn,
) -> StreamingResponse:
    """Decouple background execution from the client SSE connection so refreshes never abort a run."""
    key = (project, req.session_id)

    async def stream():
        answer = ''
        completed = False
        failure = ''
        first = True
        sequence = 0
        final_observed = False
        text_first_at = None
        text_last_at = None
        decode_total = 0.0

        def event(data):
            return 'data: ' + json.dumps(data, ensure_ascii=False) + '\n\n'

        def trajectory(role, content, **extra):
            nonlocal sequence
            sequence += 1
            item = {
                'id': str(uuid.uuid4()),
                'run_id': run_id,
                'seq': sequence,
                'role': role,
                'content': content,
                'time': tick(),
                'cycle': cycle_trace.cycle,
                'model_call_id': cycle_trace.call_id,
                **extra,
            }
            conv_db.append_trajectory(project, req.session_id, run_id, sequence, item)
            pending.append({'type': 'trajectory_item', 'item': item})

        cycle_trace.record = trajectory
        cycle_trace.publish = pending.append
        try:
            trajectory('user', req.text, kind='instruction')
            supplement_middleware.record = lambda item: trajectory('user', item['text'], kind='supplement')
            supplement_channel.notify = lambda item: pending.append(
                {
                    'type': 'supplement_received',
                    'run_id': run_id,
                    'items': [{'id': item['id'], 'text': item['text'], 'time': item['time']}],
                }
            )
            yield event({'type': 'start', 'session_id': req.session_id, 'execution': receipt.copy()})
            direct_done = False
            if not getattr(req, 'workbench_text_only', False) and not tools_ok and _IMAGE_INTENT.search(req.text or ''):
                direct_done = True
                try:
                    rewrite = await model.ainvoke(
                        [
                            {
                                'role': 'system',
                                'content': '把用户需求改写成一段可直接用于 AI 绘图的提示词：只输出提示词正文，中文，不超过 200 字，不要解释、不要引号、不要编号。',
                            },
                            {'role': 'user', 'content': req.text},
                        ]
                    )
                    image_prompt = (content_text(rewrite) or '').strip() or req.text
                    data = _http(
                        'POST',
                        '/api/images/generate',
                        {'prompt': image_prompt, 'count': 1, 'size': '', 'refs': []},
                        timeout=300,
                    )
                    files = []
                    for item in data.get('items') or []:
                        path = str(item.get('path') or '')
                        url = str(item.get('url') or '') or ('/api/file?path=' + quote(path))
                        files.append(
                            {
                                'name': item.get('name') or os.path.basename(path),
                                'path': path,
                                'url': url,
                                'kind': 'image',
                                'bytes': int(item.get('bytes') or 0),
                            }
                        )
                    for item in files:
                        key_ = item.get('url') or item.get('path')
                        if key_ and not any((m.get('url') or m.get('path')) == key_ for m in media_files):
                            media_files.append(item)
                    if files:
                        yield event({'type': 'media', 'files': files})
                    text = '当前模型渠道不支持工具调用，已直接调用生图接口出图。\n\n提示词：' + image_prompt
                    receipt['tool_count'] = 1
                    receipt['workspace_tool_count'] = 1
                except Exception as exc:
                    text = '当前模型渠道不支持工具调用，直接生图也失败了：' + str(exc)[:300]
                answer = text
                first = False
                yield event({'type': 'delta', 'text': text})

            active_history = history
            overflow_retried = False
            while True:
                source = (
                    _empty_stream()
                    if direct_done
                    else graph.astream(
                        {'messages': active_history},
                        stream_mode=['messages', 'updates'],
                        config={'recursion_limit': ask_rounds_fn(req)},
                    )
                )
                try:
                    async for mode, payload in source:
                        if not isinstance(mode, str):
                            mode, payload = 'messages', (mode, payload)
                        if mode == 'messages':
                            chunk, metadata = payload
                            usage = getattr(chunk, 'usage_metadata', None)
                            if usage and not ctx:
                                receipt['usage'] = {
                                    k: usage[k] for k in ('input_tokens', 'output_tokens', 'total_tokens') if k in usage
                                }
                            if getattr(chunk, 'type', 'ai') == 'tool':
                                continue
                            cycle_trace.chunk(chunk)
                            text = content_text(chunk)
                            if text and first:
                                first = False
                                receipt['first_token_ms'] = tick() - receipt['started_at']
                                text_first_at = time.monotonic()
                            plan_steps = (receipt.get('plan') or {}).get('steps', [])
                            can_stream = (
                                not receipt['plan_required']
                                or bool(plan_steps)
                                and all(s['status'] in ('completed', 'blocked') for s in plan_steps)
                            )
                            legacy_chunk = not hasattr(chunk, 'type')
                            if text and (can_stream or legacy_chunk) and not getattr(chunk, 'tool_call_chunks', None):
                                answer += text
                                text_last_at = time.monotonic()
                                visible = choice_rescue.public_text(answer)
                                if visible == answer:
                                    yield event({'type': 'delta', 'text': text})
                                else:
                                    yield event({'type': 'replace', 'text': visible})
                            while pending:
                                yield event(pending.popleft())
                        elif mode == 'updates':
                            if text_first_at and text_last_at and text_last_at > text_first_at:
                                decode_total += (text_last_at - text_first_at) * 1000
                            text_first_at = None
                            text_last_at = None
                            for node, state in payload.items():
                                if not isinstance(state, dict):
                                    continue
                                messages = state.get('messages', [])
                                if not isinstance(messages, list):
                                    messages = [messages]
                                for msg in messages:
                                    role = getattr(msg, 'type', '')
                                    if role == 'ai':
                                        calls = getattr(msg, 'tool_calls', []) or []
                                        public = content_text(msg)
                                        trajectory(
                                            'assistant',
                                            public,
                                            kind='tool_selection' if calls else 'final',
                                            tool_calls=[
                                                {
                                                    'id': c.get('id'),
                                                    'name': c.get('name'),
                                                    'arguments': c.get('args', {}),
                                                }
                                                for c in calls
                                            ],
                                        )
                                        if calls:
                                            if answer:
                                                answer = ''
                                                yield event({'type': 'replace', 'text': ''})
                                            for call in calls:
                                                pending.append(
                                                    {
                                                        'type': 'tool_call',
                                                        'tool': call.get('name'),
                                                        'tool_call_id': call.get('id'),
                                                        'arguments': call.get('args') or {},
                                                        'detail': tool_detail_fn(
                                                            call.get('args') or {}, call.get('name') or ''
                                                        ),
                                                        'time': tick(),
                                                    }
                                                )
                                                if call.get('name') == 'record_step_result':
                                                    step = next(
                                                        (
                                                            s
                                                            for s in (receipt.get('plan') or {}).get('steps', [])
                                                            if s['id'] == call.get('args', {}).get('step_id')
                                                        ),
                                                        None,
                                                    )
                                                    if step and step['status'] == 'pending':
                                                        step['status'] = 'running'
                                                        pending.append({'type': 'process', 'plan': receipt['plan']})
                                        else:
                                            final_observed = True
                                            if public != answer:
                                                answer = public
                                                yield event(
                                                    {'type': 'replace', 'text': choice_rescue.public_text(public)}
                                                )
                                    elif role == 'tool':
                                        receipt['tool_count'] += 1
                                        tool_name = getattr(msg, 'name', None)
                                        tool_status = getattr(msg, 'status', 'success')
                                        tool_body = content_text(msg)
                                        receipt.setdefault('tools', []).append(
                                            {'name': tool_name, 'status': tool_status, 'output': tool_body[:300]}
                                        )
                                        trajectory(
                                            'tool',
                                            tool_body,
                                            kind='tool_result',
                                            tool_name=tool_name,
                                            tool_call_id=getattr(msg, 'tool_call_id', None),
                                            status=tool_status,
                                        )
                                        pending.append(
                                            {
                                                'type': 'tool_result',
                                                'tool': tool_name,
                                                'tool_call_id': getattr(msg, 'tool_call_id', None),
                                                'ok': tool_status != 'error',
                                                'detail': tool_result_detail_fn(tool_body),
                                                'output': tool_body[:1200],
                                                'time': tick(),
                                            }
                                        )
                            while pending:
                                yield event(pending.popleft())
                    break
                except Exception as exc:
                    can_retry = (
                        not direct_done
                        and not overflow_retried
                        and not answer
                        and len(active_history) > 1
                        and is_context_overflow(exc)
                        and os.getenv('WMD_OVERFLOW_AUTO_COMPACT', '1').lower() not in ('0', 'false')
                    )
                    if not can_retry:
                        raise
                    prior_items = harness_context.messages(c)[:-1]
                    if not prior_items:
                        raise
                    overflow_retried = True
                    try:
                        saved = await harness_context.compact(
                            project, req.session_id, prior_items, model, ctx, req.model_id, req.reasoning_effort
                        )
                    except Exception:
                        raise exc
                    active_history = harness_context.assemble(prior_items, saved) + [
                        {'role': 'user', 'content': req.text}
                    ]
                    receipt['context'] = {
                        **(receipt.get('context') or {}),
                        'overflow_auto_compacted': True,
                        'compacted_messages': len(saved.get('message_ids') or []),
                    }
                    trajectory(
                        'assistant', '上游返回上下文超限，已自动压缩历史并重试本轮。', kind='compaction', tool_calls=[]
                    )
                    while pending:
                        yield event(pending.popleft())

            rescued_text, rescued_choice = choice_rescue.rescue(answer, already_asked=bool(receipt.get('choices')))
            if rescued_text != answer:
                answer = rescued_text
                yield event({'type': 'replace', 'text': answer})
            if rescued_choice:
                receipt.setdefault('choices', []).append(rescued_choice)
                yield event(rescued_choice)
            if not answer and not rescued_choice:
                raise ValueError('empty response')
            if not final_observed:
                trajectory('assistant', answer, kind='final', tool_calls=[])
            if ctx:
                run_store.update(project, run_id, status='validating', phase='validating')

                def artifact_check(item):
                    try:
                        record = ws_files.file_record(project, item['id'], req.session_id)
                        return hashlib.sha256(ws_files.file_path(record).read_bytes()).hexdigest() == item['digest']
                    except Exception:
                        return False

                receipt.update(validate_completion(receipt, answer, artifact_check))
            completed = True
        except runtime.Rollover:
            receipt['rolled_over'] = True
            raise
        except asyncio.CancelledError:
            receipt['status'] = 'cancelled'
            raise
        except Exception as exc:
            logger.error('Model request failed: %s: %s', type(exc).__name__, str(exc)[:300])
            failure = translate_chat_error(
                exc,
                ctx=ctx,
                receipt=receipt,
                history=history,
                model_name=cfg.get('model'),
                recursion_limit=ask_rounds_fn(req),
                estimate_fn=harness_context.estimate,
                input_budget_fn=harness_context.input_budget,
                run_stopped_cls=runtime.RunStopped,
            )
            if receipt['status'] != 'partial':
                receipt['status'] = 'failed'
            receipt['error'] = failure
            trajectory('assistant', failure, kind='error', tool_calls=[])
            while pending:
                yield event(pending.popleft())
            yield event({'type': 'error', 'message': failure})
        finally:
            try:
                receipt['workspace_scan'] = await asyncio.to_thread(project_files.scan_session, project, req.session_id)
            except Exception as exc:
                receipt['workspace_scan'] = {'error': str(exc)}
            receipt['finished_at'] = tick()
            receipt['duration_ms'] = receipt['finished_at'] - receipt['started_at']
            if text_first_at and text_last_at and text_last_at > text_first_at:
                decode_total += (text_last_at - text_first_at) * 1000
            output_tokens = (receipt.get('usage') or {}).get('output_tokens')
            stats = {
                'llm_ms': round(cycle_trace.llm_ms),
                'tool_ms': round(cycle_trace.tool_ms),
                'model_calls': cycle_trace.cycle,
                'tool_calls': cycle_trace.tool_calls,
                'ttft_ms': receipt.get('first_token_ms'),
                'decode_ms': round(decode_total) or None,
                'decode_tokens': output_tokens,
                'tps': round(output_tokens / (decode_total / 1000), 1) if output_tokens and decode_total > 0 else None,
            }
            receipt['timing'] = dict(stats)
            receipt['turn'] = {
                **receipt['turn'],
                'ended_at': receipt['finished_at'],
                'step_count': cycle_trace.cycle,
                'stats': stats,
            }
            if guard:
                receipt['tool_guard'] = guard.summary()
            if completed:
                receipt['status'] = (
                    'completed' if not ctx or receipt.get('outcome') == 'succeeded' else receipt['outcome']
                )
            elif receipt['status'] == 'running':
                receipt['status'] = 'cancelled'
            for s in (receipt.get('plan') or {}).get('steps', []):
                if s['status'] == 'running':
                    s['status'] = 'blocked'
                    s['output'] = s.get('output') or (
                        '执行失败，未取得本步产出' if failure else '执行中断，未取得本步产出'
                    )
            if receipt['status'] == 'cancelled':
                trajectory('assistant', '用户停止生成，任务未继续执行', kind='cancelled', tool_calls=[])
            if ctx:
                ctx.receipt_status(receipt)
            c['messages'].append(
                {
                    'id': str(uuid.uuid4()),
                    'role': 'assistant',
                    'media': media_files,
                    'text': answer + ('\n\n[生成已中断]' if answer and not completed else '')
                    or (
                        '[回复失败] ' + failure
                        if failure
                        else ('（本轮额度用尽，已自动接续到下一轮）' if receipt.get('rolled_over') else '[生成已停止]')
                    ),
                    'time': receipt['finished_at'],
                    'skill': skill_names,
                    'execution': receipt,
                }
            )
            c['updated'] = receipt['finished_at']
            receipt['event_stream'] = run_event_log.verify(receipt)
            try:
                conv_db.save_run(project, receipt)
                conv_db.append_run_events(project, run_id, run_event_log.events_of(receipt))
                conv_db.save(project, c)
            finally:
                locks.discard(key)
        if completed:
            yield event({'type': 'done', 'execution': receipt, 'time': receipt['finished_at']})

    prune_runs()
    state = {'run_id': run_id, 'started_at': tick(), 'finished': False, 'task': None, 'rollover': None}
    LIVE_RUNS[key] = state
    RUN_EVENTS[run_id] = []
    events_buffer = RUN_EVENTS[run_id]

    async def produce():
        root_token = project_files.BOUND_ROOTS.set({project: file_root})
        try:
            async for chunk in stream():
                if not chunk.startswith('data: '):
                    continue
                try:
                    payload = json.loads(chunk[6:])
                except Exception:
                    continue
                payload = {**payload, 'run_id': run_id, 'sequence': len(events_buffer) + 1}
                events_buffer.append(payload)
        except runtime.Rollover as exc:
            state['rollover'] = exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            events_buffer.append(
                {
                    'type': 'error',
                    'message': '后台任务异常：' + str(exc)[:200],
                    'run_id': run_id,
                    'sequence': len(events_buffer) + 1,
                }
            )
        finally:
            project_files.BOUND_ROOTS.reset(root_token)
            leftover = supplements.close_run(project, run_id)
            if leftover:
                events_buffer.append(
                    {
                        'type': 'supplement_undelivered',
                        'run_id': run_id,
                        'items': [{'id': i['id'], 'text': i['text'], 'time': i['time']} for i in leftover],
                        'sequence': len(events_buffer) + 1,
                    }
                )
            state['finished'] = True
            RUN_ENDED[run_id] = time.time()
            if LIVE_RUNS.get(key) is state:
                LIVE_RUNS.pop(key, None)

    task = asyncio.create_task(produce())
    state['task'] = task
    BG_TASKS.add(task)
    task.add_done_callback(lambda t: (BG_TASKS.discard(t), None)[1])

    async def sse():
        cursor = 0
        while True:
            while cursor < len(events_buffer):
                yield 'data: ' + json.dumps(events_buffer[cursor], ensure_ascii=False) + '\n\n'
                cursor += 1
            if state['finished'] and cursor >= len(events_buffer):
                break
            await asyncio.sleep(0.05)
        if state.get('rollover') is not None:
            raise state['rollover']

    return StreamingResponse(
        sse(),
        media_type='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no', 'X-Agent-Run-Id': run_id},
    )
