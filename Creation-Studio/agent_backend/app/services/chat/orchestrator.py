"""Chat orchestration service: skill normalization, context prep, tool assembly, and graph launch."""

import hashlib
import json
import logging
import os
import sys
import time
import uuid
from collections import deque
from copy import deepcopy

from fastapi import HTTPException
from langchain.agents import create_agent as _default_create_agent

from app.agent.app_packs import current as current_app_pack
from app.agent.llm.factory import (
    create_chat_model as _default_create_chat_model,
)
from app.agent.llm.factory import (
    resolve_model as _default_resolve_model,
)
from app.agent.llm.factory import (
    supports_tools as _default_supports_tools,
)
from app.agent.mcp import client as mcp
from app.agent.permissions import policy as perms
from app.agent.prompts.chat_policy import system_prompt
from app.agent.runtime import context as harness_context
from app.agent.runtime import registry, runtime
from app.agent.runtime import windows as harness_windows
from app.agent.runtime.model_gateway import ModelGateway
from app.agent.runtime.tool_gateway import ToolGateway
from app.agent.skills import skills
from app.agent.subagents import runner as subagent
from app.agent.tools import spill
from app.agent.tools.create_tools import build_creation_tools
from app.agent.tools.fs_tools import build_local_tools
from app.agent.tools.interaction_tools import build_interaction_tools
from app.agent.tools.studio_tools import build_studio_tools
from app.agent.tools.task_tools import build_task_tools
from app.agent.tools.tool_guard import ToolGuard
from app.agent.tools.web_tools import WEB_PROMPT, build_web_tools
from app.core import identity
from app.core.state import locks
from app.persistence import conversations as conv_db
from app.persistence import harness_runs as run_store
from app.services.chat import context_report, supplements
from app.services.chat.cycle_trace import CycleTrace
from app.services.chat.execution import tick
from app.services.chat.streamer import launch_background_sse
from app.services.runs import run_events as run_event_log
from app.services.sessions import goal as goal_store
from app.services.workspace import files as ws_files
from app.services.workspace import project_files

logger = logging.getLogger(__name__)

RECURSION_LIMIT = max(25, min(400, int(os.getenv('WMD_RECURSION_LIMIT', '120'))))

COMMANDS = [
    {'name': 'model', 'label': '换模型', 'description': '切换本轮使用的模型', 'kind': 'popup', 'arg': 'model'},
    {
        'name': 'think',
        'label': '换思考强度',
        'description': '调整推理强度（思考档位）',
        'kind': 'popup',
        'arg': 'think',
    },
    {
        'name': 'compact',
        'label': '压缩当前对话上下文',
        'description': '把已有历史压成摘要，历史原文仍保留',
        'kind': 'action',
        'arg': 'compact',
    },
    {'name': 'help', 'label': '命令列表', 'description': '列出全部可用命令', 'kind': 'action', 'arg': 'help'},
]

_TOOL_ARG_KEYS = (
    'command',
    'path',
    'file_path',
    'target',
    'source',
    'name',
    'file',
    'prompt',
    'query',
    'topic',
    'pattern',
    'step_id',
)
_TOOL_RESULT_KEYS = ('error', 'message', 'stderr')
_TOOL_OUTPUT_KEYS = ('path', 'name', 'file', 'url', 'output', 'stdout', 'content', 'summary')
_STUDIO_ENTITY_LABELS = {
    'projects': '项目',
    'assets': '素材库',
    'media': '媒体库',
    'episodes': '分集',
    'voices': '音色库',
    'jobs': '视频任务',
}
_EPISODE_ACTION_LABELS = {'create': '新建分集', 'rename': '重命名分集', 'assign': '归入分集'}


def _resolve_hook(name: str, default):
    """Allow transitional monkeypatching on app.main while tests migrate."""
    main_mod = sys.modules.get('app.main')
    if main_mod is not None:
        val = getattr(main_mod, name, None)
        if val is not None and val is not default:
            return val
    return default


def ask_rounds(req=None) -> int:
    return RECURSION_LIMIT


def _clip(text, limit=60):
    line = ' '.join(str(text or '').split())
    return line[:limit] + ('…' if len(line) > limit else '')


def _short_name(raw):
    text = str(raw or '').strip().replace('\\', '/').rstrip('/')
    if not text:
        return ''
    return text.rsplit('/', 1)[-1] or text


def tool_detail(args, tool_name=''):
    if not isinstance(args, dict):
        return ''
    name = str(tool_name or '').strip()
    if name == 'read_file' and (int(args.get('start_line') or 0) > 0 or int(args.get('end_line') or 0) > 0):
        base = _short_name(args.get('path') or args.get('file_path') or '')
        if base:
            s = max(1, int(args.get('start_line') or 1))
            e = int(args.get('end_line') or 0)
            return _clip(f'{base}:{s}-{e}' if e >= s else f'{base}:{s}+')
    elif name == 'run_parallel_subagents':
        tasks = args.get('tasks') or []
        count = len(tasks) if isinstance(tasks, list) else 0
        lbl = str(args.get('label') or '').strip()
        if count:
            return _clip(f'{count} 个子任务' + (f' · {lbl}' if lbl else ''))
    elif name == 'studio_query':
        ent = _STUDIO_ENTITY_LABELS.get(
            str(args.get('entity') or '').strip().lower(), str(args.get('entity') or '').strip()
        )
        extra = str(args.get('query') or args.get('rel') or '').strip()
        if ent:
            return _clip(f'{ent} · {extra}' if extra else ent)
    elif name == 'update_shot_slot':
        shot = str(args.get('shot') or '').strip()
        slot = str(args.get('slot') or '').strip()
        if shot or slot:
            return _clip(' · '.join(p for p in (shot, slot) if p))
    elif name == 'bind_asset_subject':
        subject = str(args.get('subject') or '').strip()
        rel = _short_name(args.get('rel') or '')
        if subject or rel:
            return _clip(' · '.join(p for p in (subject, rel) if p))
    elif name == 'assign_media_episode':
        act = _EPISODE_ACTION_LABELS.get(
            str(args.get('action') or '').strip().lower(), str(args.get('action') or '').strip()
        )
        rels = args.get('rels') or []
        extra = str(args.get('name') or '').strip() or (
            f'{len(rels)} 条媒体' if isinstance(rels, list) and rels else ''
        )
        if act:
            return _clip(f'{act} · {extra}' if extra else act)
    elif name in ('describe_mcp_tool', 'call_mcp_tool'):
        srv = str(args.get('server') or '').strip()
        tl = str(args.get('tool') or '').strip()
        if srv or tl:
            return _clip(' / '.join(p for p in (srv, tl) if p))
    for key in _TOOL_ARG_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return _clip(value)
    for value in args.values():
        if isinstance(value, str) and value.strip():
            return _clip(value)
    return ''


def tool_result_detail(text):
    payload = str(text or '').strip()
    if not payload:
        return ''
    try:
        data = json.loads(payload)
    except Exception:
        return _clip(payload)
    if isinstance(data, dict):
        for key in _TOOL_RESULT_KEYS:
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return _clip(value)
        for key in _TOOL_OUTPUT_KEYS:
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return _clip(value)
    return ''


def skill_material(project, topic, skill_name='', snapshot=None, plugins_fn=None):
    if not topic:
        return '', 0
    try:
        if plugins_fn is None:
            plugins_fn = ws_files.plugins
        items = snapshot if isinstance(snapshot, list) and snapshot else list(plugins_fn(project, 'skill') or [])
        record = None
        if str(topic).startswith('skill:'):
            wanted = str(topic).split(':', 1)[1]
            record = next((item for item in items if str(item.get('id')) == wanted), None)
        else:
            record = next(
                (item for item in items if item.get('topic') == topic or item.get('name') == skill_name), None
            )
        if record:
            payload = {k: record.get(k) for k in ('name', 'description', 'content', 'prompt', 'files') if record.get(k)}
            if payload:
                return json.dumps(payload, ensure_ascii=False), 1
        from app.agent.skills.creation_guidance import GUIDANCE

        doc = GUIDANCE.get(str(topic))
        if doc:
            return json.dumps(doc, ensure_ascii=False), 1
    except Exception:
        return '', 0
    return '', 0


def skill_materials(project, picks, snapshot=None, plugins_fn=None):
    texts = []
    count = 0
    fn = _resolve_hook('skill_material', skill_material)
    for pick in picks or []:
        text, used = fn(project, pick.get('topic'), pick.get('name') or '', snapshot, plugins_fn)
        if text:
            texts.append(text)
            count += used
    return '\n'.join(texts), count


def normalize_skill_request(req, project):
    names = ([req.skill] if req.skill else []) + list(req.skills or [])
    picks, clean = skills.request(project, names=names, skill_id=req.skill_id, text=req.text)
    update = {}
    if clean != req.text:
        update['text'] = clean or '按所选技能执行。'
    if picks:
        picked = [p['name'] for p in picks]
        joined = '、'.join(picked)
        if req.skill != joined:
            update['skill'] = joined
        if list(req.skills or []) != picked:
            update['skills'] = picked
    if not update:
        return req, picks
    return req.model_copy(update=update), picks


def push_supplement(channel, text: str) -> dict:
    if channel is None or channel.closed:
        raise HTTPException(409, {'message': '当前没有执行中的任务，直发已退回普通发送', 'code': 'no_active_run'})
    try:
        return {'ok': True, **channel.push(text)}
    except ValueError:
        raise HTTPException(400, '补充说明不能为空')
    except RuntimeError as exc:
        raise HTTPException(
            409, {'message': '任务已结束或补充说明过多，请稍后重试', 'code': str(exc), 'run_id': channel.run_id}
        )


async def execute_chat(req, project: str, authorization: str | None, picks):
    if runtime.enabled(project):
        if not conv_db.get_session(project, req.session_id):
            raise HTTPException(404, '会话不存在，请重新创建')
        try:
            return await runtime.execute(
                req, project, lambda round_req: run_chat(round_req, project, authorization, picks)
            )
        except BaseException:
            locks.discard((project, req.session_id))
            raise
    if run_store.busy(project, req.session_id):
        raise HTTPException(409, '会话仍有运行中的任务')
    return await run_chat(req, project, authorization, picks)


async def run_chat(req, project: str, authorization: str | None, picks=None):
    file_root = project_files.project_root(project)
    ctx = runtime.current.get()
    if picks is None:
        _, picks = normalize_skill_request(req, project)
    topics = [p['topic'] for p in picks]
    topic = topics[0] if topics else ''
    skill_names = '、'.join(p['name'] for p in picks)
    key = (project, req.session_id)
    if key in locks:
        raise HTTPException(409, '当前会话正在生成回复')
    c = conv_db.get_session(project, req.session_id)
    if not c:
        raise HTTPException(404, '会话不存在，请重新创建')
    snapshot = None
    summary = None
    checkpoint = getattr(ctx, 'resume_checkpoint', None) if ctx else None
    if checkpoint and checkpoint.get('resource_hash'):
        raise HTTPException(409, '原任务资源版本已变化，不能直接恢复')
    attachments = [ws_files.file_record(project, file_id, req.session_id) for file_id in req.file_ids]
    mode = perms.normalize(req.permission)
    perm_roots = perms.allowed_roots(project)
    permission = {
        'mode': mode,
        'label': perms.MODES[mode]['label'],
        'hint': perms.MODES[mode]['hint'],
        'roots': [str(item) for item in perm_roots],
    }

    resolve_model = _resolve_hook('resolve_model', _default_resolve_model)
    create_chat_model = _resolve_hook('create_chat_model', _default_create_chat_model)
    supports_tools = _resolve_hook('supports_tools', _default_supports_tools)
    create_agent = _resolve_hook('create_agent', _default_create_agent)

    try:
        provider, cfg = resolve_model(req.model_id, req.reasoning_effort)
        model = (
            create_chat_model(req.model_id, req.reasoning_effort)
            if req.model_id or req.reasoning_effort
            else create_chat_model()
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception:
        raise HTTPException(503, '模型配置不可用，请检查智能体服务配置')

    tools_ok = supports_tools(provider, cfg)
    project_hint = ''
    if req.project_name:
        project_hint += '当前项目：' + req.project_name + '。'
    if req.style_prompt.strip():
        project_hint += '项目风格前置（必须严格遵守，不能改写或忽略）：' + req.style_prompt.strip()[:6000] + '。'

    _window = harness_windows.context_tokens(cfg.get('model'))
    if ctx:
        ctx.budget.limits['total_tokens'] = _window
        ctx.budget.limits['output_tokens'] = min(ctx.budget.limits.get('output_tokens', 24000), max(2000, _window // 2))
        ctx.context_window = _window

    context_meta = {}
    if ctx:
        history = await harness_context.prepare(
            project, req.session_id, c, req.text, model, ctx, req.model_id, req.reasoning_effort
        )
        context_meta = ctx.context_manifest or {}
    else:
        items = harness_context.messages(c)
        saved = conv_db.get_compaction(project, req.session_id)
        history = harness_context.assemble(items, saved)
        history, context_meta = harness_context.trim_to_budget(history, req.text, cfg.get('model'))
        history.append({'role': 'user', 'content': req.text})

    now = int(time.time() * 1000)
    auto_round = int(getattr(ctx, 'round', 1) or 1) if (ctx and str(req.text or '').startswith('<auto_round>')) else 0
    c['messages'].append(
        {
            'id': str(uuid.uuid4()),
            'role': 'user',
            'text': req.text,
            'time': now,
            'resource_context': summary,
            **({'auto_round': auto_round} if auto_round else {}),
            'files': [{k: a[k] for k in ('id', 'name', 'suffix', 'size', 'status')} for a in attachments],
        }
    )
    c['updated'] = now
    if len(c['messages']) == 1:
        c['title'] = req.text[:40]
    conv_db.save(project, c)
    locks.add(key)

    run_id = ctx.run_id if ctx else str(uuid.uuid4())
    supplement_channel = supplements.open_run(project, run_id, req.session_id)
    receipt = run_event_log.trace(
        {
            'schema_version': 'agent-run/2.0',
            'id': run_id,
            'session_id': req.session_id,
            'status': 'running',
            'started_at': tick(),
            'model': cfg.get('model'),
            'provider': provider,
            'reasoning_effort': req.reasoning_effort or 'default',
            'skill': skill_names,
            'skills': [p['name'] for p in picks],
            'topics': topics,
            'history_count': len(history) - 1,
            'context_window': _window,
            'tool_count': 0,
            'workspace_tool_count': 0,
            'evidence_scope': '用户输入、会话历史、已读取的指导文档、工作空间文件与本地工具执行结果',
            'input_hash': hashlib.sha256(json.dumps(history, ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
            'steps': [],
            'tools': [],
            'summary': '',
            'plan': None,
            'artifacts': [],
        }
    )
    if ctx:
        ctx.receipt = receipt
        receipt['started_at'] = ctx.payload['started_at']
        receipt['context_manifest'] = ctx.context_manifest
        ctx.budget.publish()

    receipt['turn'] = {
        'index': 1 + sum(1 for m in history if m.get('role') == 'assistant'),
        'run_id': run_id,
        'started_at': receipt['started_at'],
        'ended_at': None,
        'step_count': 0,
        'steps': [],
        'stats': {},
    }
    receipt['resource_context'] = summary
    receipt['resource_snapshot'] = snapshot
    receipt['context'] = context_meta
    receipt['permission'] = mode
    receipt['permission_label'] = permission['label']
    receipt['permission_roots'] = permission['roots'][:8]
    receipt['tools_supported'] = bool(tools_ok)

    pending = deque()
    media_files = []

    def publish_event(evt):
        pending.append(evt)
        if isinstance(evt, dict) and evt.get('type') == 'media':
            for item in evt.get('files', []) or []:
                mkey = item.get('url') or item.get('path')
                if mkey and not any((m.get('url') or m.get('path')) == mkey for m in media_files):
                    media_files.append(item)

    sources = {}
    skill_snapshot = registry.freeze(ctx) if ctx else None
    if ctx:
        ctx.authorization = authorization
        ctx.receipt.update(identity.current.get() or {'security_mode': 'development'})
        ctx.sources = sources
        if checkpoint:
            receipt['plan'] = deepcopy(checkpoint['plan'])
            receipt['artifacts'] = deepcopy(checkpoint.get('artifacts', []))
            sources.update(deepcopy(checkpoint.get('sources', {})))
            receipt['parent_run_id'] = req.parent_run_id
        elif getattr(ctx, 'carry_plan', None):
            receipt['plan'] = deepcopy(ctx.carry_plan)
            receipt['artifacts'] = deepcopy(ctx.carry_artifacts or [])
            receipt['round'] = int(getattr(ctx, 'round', 1) or 1)
            receipt['rounds'] = list(getattr(ctx, 'rounds', []) or [])

    receipt['plan_required'] = bool(picks or checkpoint or (ctx and getattr(ctx, 'carry_plan', None)))
    skill_list = skills.catalog(project)
    allowed = {item['topic'] for item in skill_list}
    allowed.update(topics)
    goal_state = goal_store.bump_turn(project, req.session_id)
    if goal_state:
        receipt['goal'] = goal_state

    tools = build_task_tools(
        receipt,
        req.text,
        pending.append,
        sources,
        project=project,
        session_id=req.session_id,
        skill_snapshot=skill_snapshot,
        allowed_topics=allowed,
    )
    if not picks and not checkpoint:
        tools = [tool for tool in tools if tool.name not in ('create_task_plan', 'record_step_result')]

    summary_prompt = (
        '本轮未绑定外部数据资源；项目风格、附件和对话历史是本地材料；外部资料需通过联网工具实际检索并引用来源。'
    )
    if checkpoint:
        summary_prompt += (
            '恢复例外：沿用已有计划，禁止重建计划或重复已完成步骤与交付文件，只继续未完成部分；本轮恢复仅允许读取和记录步骤，不允许新文件写入。已有任务状态：'
            + json.dumps({'plan': receipt['plan'], 'artifacts': receipt['artifacts']}, ensure_ascii=False)
        )
    elif getattr(ctx, 'carry_plan', None):
        summary_prompt += (
            '换轮续跑：这是同一条任务的第 '
            + str(int(getattr(ctx, 'round', 1) or 1))
            + ' 轮。沿用会话里已有的计划与已落盘文件，先从第一个未完成的步骤接着做，禁止重建计划、禁止重写已完成的文件；补齐后继续推进剩下的步骤。已有任务状态：'
            + json.dumps({'plan': receipt['plan'], 'artifacts': receipt['artifacts']}, ensure_ascii=False)
        )

    if req.skill_id:
        available = skill_snapshot if skill_snapshot is not None else ws_files.plugins(project, 'skill')
        if not any(item.get('id') == req.skill_id and item.get('enabled', True) for item in available):
            supplements.close_run(project, run_id)
            locks.discard(key)
            raise HTTPException(400, '所选技能不存在或已停用，请重新选择')

    if req.web_search:
        tools += build_web_tools()
    tools += build_creation_tools(publish_event, project, req.session_id)
    tools += build_studio_tools(project=project, mode=mode)
    tools += build_interaction_tools(publish_event, receipt)
    tools += build_local_tools(
        project=project,
        session_id=req.session_id,
        mode=mode,
        roots=perm_roots,
        publish=pending.append,
        receipt=receipt,
        available_sources=sources,
    )
    tools += spill.build_spill_tools()
    tools += mcp.build_mcp_tools(current_app_pack().mcp_servers, project=project, run_id=run_id)
    tools += goal_store.build_goal_tools(project, req.session_id)

    if mode == 'readonly':
        tools = [
            tool
            for tool in tools
            if tool.name
            not in (
                'create_workspace_artifact',
                'publish_artifact',
                'generate_image',
                'submit_video_job',
                'extract_frames',
                'bind_asset_subject',
                'update_shot_slot',
                'assign_media_episode',
            )
        ]

    base_prompt = system_prompt(
        topic,
        skill_names,
        project_hint,
        summary_prompt,
        [
            {k: a[k] for k in ('id', 'name', 'status', 'suffix')} | {'excerpt': (a.get('text') or '')[:600]}
            for a in attachments
        ],
        bool(checkpoint),
        permission=permission,
        skill_catalog=skill_list,
        selection=picks,
    )
    if any(t.name == 'web_search' for t in tools):
        base_prompt += WEB_PROMPT
    else:
        base_prompt += '\n【联网检索关闭】本轮未启用联网检索，不可声称已搜索或读取网络网页，也不要通过命令工具绕过联网开关。需要实时资料时提示用户开启输入框旁的联网检索。'
    base_prompt += goal_store.prompt_block(goal_state)
    base_prompt += mcp.lazy_prompt_block()
    if not tools_ok:
        base_prompt += (
            '\n\n【渠道能力】当前模型所在渠道不支持工具调用（function calling），所以本地文件工具、命令工具、生图生视频工具都无法执行。'
            '禁止声称已经调用工具或已经写盘；需要落盘/移动文件时，如实说明是渠道限制，并提示用户把模型切到支持工具调用的渠道（deepseek-flash、gemini-3.8-flash），'
            '权限档位（' + permission['label'] + '）本身不是失败原因。'
        )

    skill_text, skill_used = skill_materials(project, picks, skill_snapshot)
    if tools_ok:
        sub_model_factory = (
            (lambda: create_chat_model(req.model_id, req.reasoning_effort))
            if (req.model_id or req.reasoning_effort)
            else create_chat_model
        )
        tools += subagent.build_tools(
            project=project,
            parent_run_id=run_id,
            model=model,
            tools=tools,
            system_prompt=base_prompt,
            depth=0,
            create_agent=create_agent,
            model_factory=sub_model_factory,
            publish=publish_event,
        )

    receipt['context'] = {
        **(receipt.get('context') or {}),
        'report': context_report.build(
            history,
            tools,
            base_prompt,
            skill_text,
            _window,
            tool_count=len(tools),
            skill_count=skill_used,
            tool_names=[getattr(tool, 'name', '') for tool in tools],
        ),
    }

    guard = None
    supplement_middleware = supplements.SupplementChannel(supplement_channel, publish=publish_event, receipt=receipt)
    try:
        middlewares = []
        if ctx:
            middlewares += [ModelGateway(ctx), supplement_middleware, ToolGateway(ctx, tools)]
        else:
            guard = ToolGuard(project=project, run_id=run_id)
            middlewares.append(guard)
            middlewares.append(supplement_middleware)
        cycle_trace = CycleTrace()
        middlewares.append(cycle_trace)
        graph = create_agent(model=model, tools=tools, middleware=middlewares, system_prompt=base_prompt)
    except Exception as exc:
        logger.exception('智能体工具初始化失败：%s', exc)
        supplements.close_run(project, run_id)
        locks.discard(key)
        raise HTTPException(503, '智能体工具初始化失败')

    return launch_background_sse(
        project=project,
        req=req,
        c=c,
        run_id=run_id,
        file_root=file_root,
        ctx=ctx,
        cfg=cfg,
        model=model,
        graph=graph,
        history=history,
        tools_ok=tools_ok,
        skill_names=skill_names,
        receipt=receipt,
        pending=pending,
        media_files=media_files,
        guard=guard,
        cycle_trace=cycle_trace,
        supplement_channel=supplement_channel,
        supplement_middleware=supplement_middleware,
        ask_rounds_fn=ask_rounds,
        tool_detail_fn=tool_detail,
        tool_result_detail_fn=tool_result_detail,
    )
